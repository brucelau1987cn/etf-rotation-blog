import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { DatabaseSync } from 'node:sqlite';
import { createPredictionHandlers } from '../functions/api/public/v1/a-index-opening-predictions.js';
import { run, readCliToken } from '../scripts/etf_index_opening_predictions_cron.mjs';

const clock = (time = '09:47:00') => () => new Date(`2026-11-30T${time}+08:00`);
const forbidden = () => { throw new Error('unexpected I/O'); };
const API = 'https://etf.peekabo.cc/api/public/v1/a-index-opening-predictions';
const SYMBOLS = [['sh000001', '上证指数'], ['sh000852', '中证1000']];
const DAY = '2026-11-30';
function ledger() {
  const records = SYMBOLS.flatMap(([symbol, name]) => ['initial', 'confirm', 'final'].map(phase => ({
    date: DAY, symbol, name, phase, cutoff: {initial:'09:45',confirm:'10:00',final:'11:00'}[phase],
    frozen_at: `${DAY}T${{initial:'09:47',confirm:'10:02',final:'11:02'}[phase]}:00+08:00`,
    status: 'frozen', prediction: 'up', reason: 'momentum', previous_close: 3000,
    cutoff_price: 3010, evidence_hash: 'a'.repeat(64), actual: null, hit: null,
  })));
  return {status: 'ok', rule: {version: 'opening-momentum-v2', threshold_pct: 0.2, target: 'close_vs_previous_close', method: 'momentum'}, records,
    summary: records.map(({symbol, phase}) => ({symbol, phase, expected: 10, frozen: 8, missing: 2, settled: 6, hits: 4, accuracy: 100 * 4 / 6, coverage: 80})), dates: [DAY]};
}
const response = (data, status = 200) => new Response(JSON.stringify(data), {status, headers: {'Content-Type': 'application/json'}});
function transport(post = ledger(), get = post) {
  const calls = [];
  return {calls, request: async (url, options) => {calls.push({url, options}); return response(options.method === 'POST' ? post : get);}};
}

test('freezes with phase-only authenticated POST and verifies same-day GET before reporting', async () => {
  const {request, calls} = transport();
  const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request});
  assert.equal(result.code, 0);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].url, API);
  assert.deepEqual(JSON.parse(calls[0].options.body), {phase: 'initial'});
  assert.equal(calls[0].options.headers.Authorization, 'Bearer test-token');
  assert.equal(calls[0].options.redirect, 'error');
  assert.ok(calls[0].options.signal instanceof AbortSignal);
  assert.equal(calls[1].url, `${API}?date=${DAY}&version=opening-momentum-v2`);
  assert.equal(calls[1].options.method, 'GET');
  assert.equal(calls[1].options.headers.Authorization, undefined);
  assert.match(result.text, /初判 🔴 涨/);
  assert.match(result.text, /确认 🔴 涨/);
  assert.match(result.text, /±0\.20%/);
  assert.match(result.text, /累计命中  初判 4\/6 66\.67%/);
  assert.match(result.text, /样本覆盖  初判 8\/10 80\.00%/);
  assert.doesNotMatch(result.text, /test-token/);
});

test('calendar skip is silent after one POST', async () => {
  const {request, calls} = transport({status: 'skipped', reason: 'holiday'});
  assert.deepEqual(await run('initial', {now: clock(), readToken: async () => 'test-token', request}), {code: 0, text: ''});
  assert.equal(calls.length, 1);
});

test('readback mutation and wrong-day or duplicate rows block verified success', async () => {
  for (const mutate of [
    data => {data.records[0].prediction = 'down';},
    data => {data.records[0].evidence = {bars: []};},
    data => {data.records[0].date = '2026-11-27';},
    data => {data.records.push({...data.records[0]});},
    data => {data.rule.threshold_pct = 0.3;},
    data => {data.summary[0].accuracy = 99;},
  ]) {
    const post = ledger();
    const get = structuredClone(post);
    mutate(get);
    const {request} = transport(post, get);
    const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request});
    assert.equal(result.code, 1);
    assert.match(result.text, /STAGING BLOCKER/);
  }
});

test('503 and secret-bearing failures stay sanitized with at most three attempts', async () => {
  for (const requestResult of [() => response({error: 'private database detail test-token'}, 503), () => {throw new Error('private test-token');}]) {
    let calls = 0;
    const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request: async () => {calls++; return requestResult();}});
    assert.equal(result.code, 1);
    assert.equal(calls, 3);
    assert.doesNotMatch(result.text, /private|database|test-token/);
  }
});

test('transient transport recovers within three attempts', async () => {
  let posts = 0;
  const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request: async (url, options) => {
    if (options.method === 'POST' && ++posts < 3) throw new Error('transient');
    return response(ledger());
  }});
  assert.equal(result.code, 0);
  assert.equal(posts, 3);
});

test('window closure during token lookup prevents POST', async () => {
  let at = '09:47:00';
  const result = await run('initial', {now: () => clock(at)(), readToken: async () => {at = '09:49:00'; return 'test-token';}, request: forbidden});
  assert.deepEqual(result, {code: 0, text: ''});
});

test('retry never freezes after the window closes', async () => {
  let at = '09:48:50';
  let calls = 0;
  const result = await run('initial', {now: () => clock(at)(), readToken: async () => 'test-token', request: async () => {calls++; at = '09:49:00'; throw new Error('lost');}});
  assert.equal(calls, 1);
  assert.equal(result.code, 1);
});

test('body, content type, and UTF-8 guards reject invalid responses', async () => {
  for (const make of [
    () => new Response(' '.repeat(131073), {headers: {'Content-Type': 'application/json'}}),
    () => new Response(JSON.stringify(ledger()), {headers: {'Content-Type': 'text/plain'}}),
    () => new Response(Uint8Array.from([0xff, 0xfe]), {headers: {'Content-Type': 'application/json'}}),
  ]) {
    let calls = 0;
    const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request: async () => {calls++; return make();}});
    assert.equal(result.code, 1);
    assert.equal(calls, 3);
  }
});

test('invalid credentials block all requests without echoing the value', async () => {
  for (const token of ['', undefined, 'secret\nheader', 'secret token']) {
    let calls = 0;
    const result = await run('initial', {now: clock(), readToken: async () => token, request: async () => {calls++; return response(ledger());}});
    assert.equal(result.code, 1);
    assert.equal(calls, 0);
    assert.doesNotMatch(result.text, /secret/);
  }
});

test('settlement prints actual direction and the hit of both frozen versions', async () => {
  const data = ledger();
  for (const row of data.records) {
    row.actual = {close: 3020, change_pct: 2 / 3, direction: 'up', settled_at: `${DAY}T15:09:00+08:00`};
    row.hit = true;
  }
  const {request, calls} = transport(data);
  const result = await run('settle', {now: clock('15:09:00'), readToken: async () => 'test-token', request});
  assert.equal(result.code, 0);
  assert.deepEqual(JSON.parse(calls[0].options.body), {phase: 'settle'});
  assert.match(result.text, /收盘 3020\.00（\+0\.67%）🔴 涨/);
  assert.match(result.text, /初判 .*结算 命中 ✅/);
  assert.match(result.text, /确认 .*结算 命中 ✅/);
});

test('partial unavailable retains the verified index plus sample coverage', async () => {
  const data = ledger();
  Object.assign(data.records[3], {status: 'missing', prediction: null, previous_close: null, cutoff_price: null, evidence_hash: null, frozen_at: null, reason: 'private provider error test-token'});
  const {request, calls} = transport(data);
  const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request});
  assert.equal(result.code, 1);
  assert.equal(calls.filter(c => c.options.method === 'POST').length, 3);
  assert.match(result.text, /STAGING BLOCKER/);
  assert.match(result.text, /初判 🔴 涨/);
  assert.match(result.text, /初判 ⚠️ UNAVAILABLE/);
  assert.match(result.text, /样本覆盖/);
  assert.doesNotMatch(result.text, /private|test-token/);
});

test('initial tolerates pending confirmation with null sample accuracy', async () => {
  const data = ledger();
  for (const row of data.records.filter(r => r.phase !== 'initial')) Object.assign(row, {status: 'missing', prediction: null, previous_close: null, cutoff_price: null, evidence_hash: null, frozen_at: null, reason: 'pending'});
  for (const stat of data.summary) Object.assign(stat, {expected: 1, frozen: stat.phase === 'initial' ? 1 : 0, missing: stat.phase === 'initial' ? 0 : 1, settled: 0, hits: 0, accuracy: null, coverage: stat.phase === 'initial' ? 100 : 0});
  const {request} = transport(data);
  const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request});
  assert.equal(result.code, 0);
  assert.match(result.text, /确认 ⏳ 待10:00冻结/);
  assert.match(result.text, /累计命中  初判 0\/0 —/);
});

test('CLI token reader parses env data without evaluating shell expressions', async () => {
  for (const line of ['LOW_CHIP_SYNC_TOKEN=test-token', 'export LOW_CHIP_SYNC_TOKEN="test-token"', "LOW_CHIP_SYNC_TOKEN='test-token'", 'LOW_CHIP_SYNC_TOKEN=test-token # note']) {
    const token = await readCliToken(async (path, options) => {
      assert.equal(path, '/root/.hermes/credentials/low-chip-sync.env');
      assert.equal(options.encoding, 'utf8');
      return `# credential fixture\nOTHER=ignored\n${line}\n`;
    });
    assert.equal(token, 'test-token');
  }
  for (const text of ['', 'LOW_CHIP_SYNC_TOKEN=', 'LOW_CHIP_SYNC_TOKEN=$(danger)', 'LOW_CHIP_SYNC_TOKEN="${SECRET}"', 'LOW_CHIP_SYNC_TOKEN=a\nLOW_CHIP_SYNC_TOKEN=b', 'LOW_CHIP_SYNC_TOKEN="unterminated']) {
    await assert.rejects(() => readCliToken(async () => text), /Credential unavailable/);
  }
});

test('in-flight deadline bounds a nonresponsive injected transport', async () => {
  let calls = 0;
  const keepAlive = setTimeout(() => {}, 1000);
  try {
    const result = await run('initial', {now: clock('09:48:59'), requestTimeoutMs: 10, readToken: async () => 'test-token', request: async () => {calls++; return new Promise(() => {});}});
    assert.equal(result.code, 1);
    assert.equal(calls, 3);
  } finally {clearTimeout(keepAlive);}
});

test('repository wrappers retain fixed no-agent phases and use the repository CLI', async () => {
  for (const phase of ['initial', 'confirm', 'final', 'settle']) {
    const source = await readFile(new URL(`../scripts/run_etf_opening_${phase}.sh`, import.meta.url), 'utf8');
    assert.equal(source, `#!/usr/bin/env bash\nset -euo pipefail\nexec /usr/local/bin/node /root/projects/etf-rotation-blog/scripts/etf_index_opening_predictions_cron.mjs ${phase}\n`);
  }
});

test('CLI invokes run only at direct entry and injects the real credential reader', async () => {
  const source = await readFile(new URL('../scripts/etf_index_opening_predictions_cron.mjs', import.meta.url), 'utf8');
  assert.match(source, /pathToFileURL\(process\.argv\[1\]\)\.href\s*===\s*import\.meta\.url/);
  assert.match(source, /run\(process\.argv\[2\],\s*\{readToken:\s*readCliToken,\s*request:\s*fetch\}\)/);
  assert.doesNotMatch(source, /buildIndexView|calendar_worker|child_process/);
});

test('invalid phase reports a sanitized usage blocker before all I/O', async () => {
  for (const phase of ['INITIAL', '__proto__', 'toString', '', undefined]) {
    assert.deepEqual(await run(phase, {now: clock(), readToken: forbidden, request: forbidden}), {code: 2, text: 'STAGING BLOCKER：预测阶段参数无效'});
  }
});

test('all fixed phase windows include their opening boundary and scheduled minute', async () => {
  for (const [phase, times] of Object.entries({initial: ['09:46:00', '09:47:00', '09:48:59'], confirm: ['10:01:00', '10:02:00', '10:03:59'], final:['11:01:00','11:02:00','11:03:59'], settle: ['15:08:00', '15:09:00', '15:14:59']})) {
    for (const time of times) {
      const data = ledger();
      if (phase === 'settle') for (const row of data.records) {row.actual = {close: 3020, change_pct: 2 / 3, direction: 'up', settled_at: `${DAY}T15:09:00+08:00`}; row.hit = true;}
      const {request, calls} = transport(data);
      assert.equal((await run(phase, {now: clock(time), readToken: async () => 'test-token', request})).code, 0);
      assert.deepEqual(JSON.parse(calls[0].options.body), {phase});
    }
  }
});

test('malformed evidence and cross-field metrics fail closed even when readback matches', async () => {
  for (const mutate of [
    data => {data.records[0].prediction = 'toString';},
    data => {data.records[0].phase = 'toString';},
    data => {data.records[0].frozen_at = 'November 30, 2026 09:47:00 GMT+0800';},
    data => {data.records[0].evidence_hash = '';},
    data => {data.records[0].previous_close = 0;},
    data => {data.records[0].actual = {close: 3020, change_pct: 2 / 3, direction: 'up', settled_at: `${DAY}T15:09:00+08:00`};},
    data => {data.summary[0].coverage = 0.8;},
    data => {data.summary[0].missing = 0;},
  ]) {
    const data = ledger(); mutate(data);
    const {request} = transport(data);
    const result = await run('confirm', {now: clock('10:02:00'), readToken: async () => 'test-token', request});
    assert.equal(result.code, 1);
    assert.match(result.text, /STAGING BLOCKER/);
  }
});

test('later degraded attempts preserve the strongest verified partial result', async () => {
  const partial = ledger();
  const absent = row => Object.assign(row, {status: 'missing', prediction: null, previous_close: null, cutoff_price: null, evidence_hash: null, frozen_at: null, reason: 'unavailable'});
  absent(partial.records[3]);
  const degraded = structuredClone(partial);
  degraded.records.forEach(absent);
  let attempt = 0;
  const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request: async (url, options) => {
    if (options.method === 'POST') attempt++;
    return response(attempt === 1 ? partial : degraded);
  }});
  assert.equal(result.code, 1);
  assert.equal(attempt, 3);
  assert.match(result.text, /初判 🔴 涨/);
});

test('sparse initial records permit future confirmation and zero-expected summary groups', async () => {
  const data = ledger();
  data.records = data.records.filter(row => row.phase === 'initial');
  for (const stat of data.summary.filter(row => row.phase !== 'initial')) Object.assign(stat, {expected: 0, frozen: 0, missing: 0, settled: 0, hits: 0, accuracy: null, coverage: null});
  const {request, calls} = transport(data);
  const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request});
  assert.equal(result.code, 0);
  assert.equal(calls.length, 2);
  assert.match(result.text, /确认 ⏳ 待10:00冻结/);
});

test('sparse due-stage records produce verified partial reporting', async () => {
  const data = ledger();
  data.records = data.records.filter(row => !(row.symbol === 'sh000852' && row.phase !== 'initial'));
  const {request} = transport(data);
  const result = await run('confirm', {now: clock('10:02:00'), readToken: async () => 'test-token', request});
  assert.equal(result.code, 1);
  assert.match(result.text, /确认 🔴 涨/);
  assert.match(result.text, /确认 ⚠️ UNAVAILABLE/);
});

test('API ok skipped flags are silent after one authenticated POST', async () => {
  for (const skipped of ['market_closed', 'outside_window']) {
    const {request, calls} = transport({status: 'ok', skipped});
    assert.deepEqual(await run('initial', {now: clock(), readToken: async () => 'test-token', request}), {code: 0, text: ''});
    assert.equal(calls.length, 1);
  }
});

function settledLedger(missingCount = 6) {
  const data = ledger();
  data.records.forEach((row, index) => {
    row.actual = {close: 3020, change_pct: 2 / 3, direction: 'up', settled_at: `${DAY}T15:09:00+08:00`};
    row.hit = true;
    if (index < missingCount) Object.assign(row, {status: 'missing', prediction: null, previous_close: null, cutoff_price: null, evidence_hash: null, frozen_at: null, reason: '未在冻结窗口内生成预测（上线前/行情故障）', hit: null});
  });
  data.summary = data.records.map(({symbol, phase, status}) => ({symbol, phase, expected: 1, frozen: status === 'frozen' ? 1 : 0, missing: status === 'missing' ? 1 : 0, settled: status === 'frozen' ? 1 : 0, hits: status === 'frozen' ? 1 : 0, accuracy: status === 'frozen' ? 100 : null, coverage: status === 'frozen' ? 100 : 0}));
  return data;
}

test('six verified missing predictions with six actuals complete settlement with historical coverage warning', async () => {
  const {request, calls} = transport(settledLedger());
  const result = await run('settle', {now: clock('15:09:00'), readToken: async () => 'test-token', request});
  assert.equal(result.code, 0, result.text);
  assert.equal(calls.length, 2);
  assert.deepEqual(JSON.parse(calls[0].options.body), {phase: 'settle'});
  assert.equal(calls[1].url, `${API}?date=${DAY}&version=opening-momentum-v2`);
  assert.equal((result.text.match(/MISSING（未按时冻结）/g) || []).length, 6);
  assert.equal((result.text.match(/｜结算 未计分/g) || []).length, 6);
  assert.equal((result.text.match(/0\/1 0\.00%/g) || []).length, 6);
  assert.match(result.text, /历史覆盖警示/);
  assert.doesNotMatch(result.text, /STAGING BLOCKER/);
});

test('mixed frozen and missing rows with all actuals complete verified settlement', async () => {
  const data = settledLedger(3);
  const {request, calls} = transport(data);
  const result = await run('settle', {now: clock('15:09:00'), readToken: async () => 'test-token', request});
  assert.equal(result.code, 0, result.text);
  assert.equal(calls.length, 2);
  assert.equal((result.text.match(/MISSING（未按时冻结）/g) || []).length, 3);
  assert.equal((result.text.match(/｜结算 命中/g) || []).length, 3);
  assert.match(result.text, /历史覆盖警示/);
  assert.doesNotMatch(result.text, /STAGING BLOCKER/);
});

test('settlement with one missing actual fails after verified POST GET retries', async () => {
  for (const missingCount of [0, 3, 6]) {
    const data = settledLedger(missingCount);
    data.records[0].actual = null;
    data.records[0].hit = null;
    const {request, calls} = transport(data);
    const result = await run('settle', {now: clock('15:09:00'), readToken: async () => 'test-token', request});
    assert.equal(result.code, 1);
    assert.equal(calls.length, 6);
    assert.match(result.text, /实际收盘 UNAVAILABLE（结算待验证）/);
    assert.match(result.text, /STAGING BLOCKER/);
  }
});

test('settlement with absent row fails even when all remaining actuals validate', async () => {
  const data = settledLedger();
  data.records.pop();
  const {request, calls} = transport(data);
  const result = await run('settle', {now: clock('15:09:00'), readToken: async () => 'test-token', request});
  assert.equal(result.code, 1);
  assert.equal(calls.length, 6);
  assert.match(result.text, /终判 ⚠️ UNAVAILABLE/);
  assert.match(result.text, /STAGING BLOCKER/);
});

test('each freeze phase fails for a missing due row while future rows stay pending', async () => {
  for (const [phase, time] of [['initial', '09:47:00'], ['confirm', '10:02:00'], ['final', '11:02:00']]) {
    const data = settledLedger(0);
    const row = data.records.find(row => row.phase === phase);
    Object.assign(row, {status: 'missing', prediction: null, previous_close: null, cutoff_price: null, evidence_hash: null, frozen_at: null, reason: 'missed', hit: null});
    data.records = data.records.filter(row => ['initial', 'confirm', 'final'].indexOf(row.phase) <= ['initial', 'confirm', 'final'].indexOf(phase));
    const {request, calls} = transport(data);
    const result = await run(phase, {now: clock(time), readToken: async () => 'test-token', request});
    assert.equal(result.code, 1, phase);
    assert.equal(calls.length, 6);
    assert.match(result.text, /STAGING BLOCKER/);
  }
});

test('malformed missing-row actuals fail closed even with identical POST GET bodies', async () => {
  for (const mutate of [
    actual => {actual.close = 0;},
    actual => {actual.change_pct = '0.67';},
    actual => {actual.direction = 'toString';},
    actual => {actual.settled_at = 'invalid';},
  ]) {
    const data = settledLedger();
    mutate(data.records[0].actual);
    const {request, calls} = transport(data);
    const result = await run('settle', {now: clock('15:09:00'), readToken: async () => 'test-token', request});
    assert.equal(result.code, 1);
    assert.equal(calls.length, 6);
    assert.match(result.text, /STAGING BLOCKER/);
    assert.doesNotMatch(result.text, /实际收盘/);
  }
});

test('missing prediction can carry an actual settlement with null score', async () => {
  const data = ledger();
  for (const row of data.records) {row.actual = {close: 3020, change_pct: 2 / 3, direction: 'up', settled_at: `${DAY}T15:09:00+08:00`}; row.hit = true;}
  Object.assign(data.records[0], {status: 'missing', prediction: null, previous_close: null, cutoff_price: null, evidence_hash: null, frozen_at: null, reason: 'missing', hit: null});
  const result = await run('settle', {now: clock('15:09:00'), readToken: async () => 'test-token', request: transport(data).request});
  assert.equal(result.code, 0);
  assert.match(result.text, /收盘 3020\.00（\+0\.67%）🔴 涨/);
  assert.match(result.text, /初判 .*结算 未计分/);
  assert.match(result.text, /确认 🔴 涨/);
});

test('sparse readback requires the exact same record set', async () => {
  const post = ledger(); post.records = post.records.filter(row => row.phase === 'initial');
  for (const get of [{...post, records: post.records.slice(1)}, ledger()]) {
    const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request: transport(post, get).request});
    assert.equal(result.code, 1);
    assert.doesNotMatch(result.text, /初判 🔴 涨/);
  }
});

// D1 transport double follows the backend tests: real in-memory SQL only.
async function apiFixture(t, {closed = false, serverTime = null} = {}) {
  const sql = new DatabaseSync(':memory:');
  t.after(() => sql.close());
  for (const file of ['0002_market_calendar.sql', '0023_a_index_opening_predictions.sql','0024_a_index_opening_predictions_v2.sql']) sql.exec(await readFile(new URL(`../migrations/${file}`, import.meta.url), 'utf8'));
  sql.prepare("INSERT INTO market_calendar(market,trade_date,is_open,source) VALUES ('CN_A',?,?, 'offline-test')").run(DAY, closed ? 0 : 1);
  const DB = {prepare(query) {
    const stmt = sql.prepare(query);
    const bind = (...args) => ({all: async () => ({results: stmt.all(...args)}), first: async () => stmt.get(...args) || null, run: async () => ({success: true, meta: {changes: Number(stmt.run(...args).changes)}})});
    return {...bind(), bind};
  }, async batch(statements) {sql.exec('BEGIN'); try {const out = []; for (const statement of statements) out.push(await statement.run()); sql.exec('COMMIT'); return out;} catch (error) {sql.exec('ROLLBACK'); throw error;}}};
  let time = '09:47:00';
  const now = () => clock(time)();
  const calls = [];
  const handlers = createPredictionHandlers({now: () => clock(serverTime || time)().getTime(), snapshot: async () => Response.json({source: '腾讯行情', indices: SYMBOLS.map(([symbol, name]) => ({symbol, name, quoteAt: `${DAY}T${time}+08:00`, days: [{date: DAY, previousClose: 100, bars: ['09:35','09:40','09:45','09:50','09:55','10:00','10:05','10:10','10:15','10:20','10:25','10:30','10:35','10:40','10:45','10:50','10:55','11:00'].map(time => ({time, open: 100, high: 101, low: 99, close: 100.3})), close: 101}]}))})});
  const request = async (url, options) => {
    calls.push({url, options});
    const context = {request: new Request(url, options), env: {DB, LOW_CHIP_SYNC_TOKEN: 'test-token'}};
    return options.method === 'POST' ? handlers.onRequestPost(context) : handlers.onRequestGet(context);
  };
  return {sql, calls, setTime: value => {time = value;}, run: phase => run(phase, {now, readToken: async () => 'test-token', request})};
}

test('real API to client freezes two initial rows, confirms four, and settles both versions offline', async t => {
  const app = await apiFixture(t);
  let result = await app.run('initial');
  assert.equal(result.code, 0, result.text);
  assert.match(result.text, /确认 ⏳ 待10:00冻结/);
  assert.equal(app.sql.prepare('SELECT count(*) n FROM a_index_opening_predictions_v2').get().n, 2);
  app.setTime('10:02:00'); result = await app.run('confirm');
  assert.equal(result.code, 0, result.text);
  assert.equal(app.sql.prepare('SELECT count(*) n FROM a_index_opening_predictions_v2').get().n, 4);
  app.setTime('11:02:00'); result = await app.run('final');
  assert.equal(app.sql.prepare('SELECT count(*) n FROM a_index_opening_predictions_v2').get().n, 6);
  app.setTime('15:09:00'); result = await app.run('settle');
  assert.equal(result.code, 0, result.text);
  assert.match(result.text, /初判 .*结算 命中 ✅/);
  assert.match(result.text, /确认 .*结算 命中 ✅/);
  assert.match(result.text, /初判 1\/1 100\.00%/);
  assert.equal(app.calls.length, 8);
  assert.ok(app.calls.filter(call => call.options.method === 'GET').every(call => call.url === `${API}?date=${DAY}&version=opening-momentum-v2`));
});

test('real API missing initial predictions retain actual close and null hit through client readback', async t => {
  const app = await apiFixture(t);
  app.setTime('10:02:00');
  let result = await app.run('confirm');
  assert.equal(result.code, 1);
  assert.match(result.text, /初判 ⚠️ UNAVAILABLE/);
  assert.match(result.text, /确认 🔴 涨/);
  app.setTime('15:09:00'); result = await app.run('settle');
  assert.equal(result.code, 0);
  assert.match(result.text, /历史覆盖警示/);
  assert.doesNotMatch(result.text, /STAGING BLOCKER/);
  assert.match(result.text, /收盘 101\.00（\+1\.00%）🔴 涨/);
  assert.match(result.text, /初判 .*结算 未计分/);
  assert.match(result.text, /确认 .*结算 命中 ✅/);
  assert.match(result.text, /累计命中  初判 0\/0 —/);
  assert.match(result.text, /样本覆盖  初判 0\/1 0\.00%/);
});

test('real API closed calendar and server window skip stay silent offline', async t => {
  for (const options of [{closed: true}, {serverTime: '09:45:00'}]) {
    const app = await apiFixture(t, options);
    assert.deepEqual(await app.run('initial'), {code: 0, text: ''});
    assert.equal(app.calls.length, 1);
  }
});

test('outside each Beijing execution window stays silent and performs zero I/O', async () => {
  for (const [phase, times] of Object.entries({
    initial: ['09:45:59', '09:49:00', '15:09:00'],
    confirm: ['10:00:59', '10:04:00'],
    final:['11:00:59','11:04:00'],
    settle: ['15:07:59', '15:15:00'],
  })) {
    for (const time of times) {
      assert.deepEqual(await run(phase, {now: clock(time), readToken: forbidden, request: forbidden}), {code: 0, text: ''});
    }
  }
});

test('six-group readback accepts 64-128 KiB bounded evidence and labels phase-specific pending stages',async()=>{
 const data=ledger();data.records.forEach(r=>r.evidence={proof:'x'.repeat(12000)});
 assert.ok(Buffer.byteLength(JSON.stringify(data))>65536);assert.ok(Buffer.byteLength(JSON.stringify(data))<=131072);
 const result=await run('final',{now:clock('11:02:00'),readToken:async()=> 'test-token',request:transport(data).request});assert.equal(result.code,0);assert.match(result.text,/opening-momentum-v2/);assert.match(result.text,/终判 🔴 涨/);
 const pending=ledger();pending.records=pending.records.filter(r=>r.phase!=='final');const confirm=await run('confirm',{now:clock('10:02:00'),readToken:async()=> 'test-token',request:transport(pending).request});assert.equal(confirm.code,0);assert.match(confirm.text,/终判 ⏳ 待11:00冻结/);
});

test('all-missing settlement still prints the verified actual close in each index header', async () => {
  const {request} = transport(settledLedger());
  const result = await run('settle', {now: clock('15:09:00'), readToken: async () => 'test-token', request});
  assert.match(result.text, /收盘 3020\.00（\+0\.67%）🔴 涨/);
  assert.equal((result.text.match(/收盘 3020\.00/g) || []).length, 2);
});

test('direction icons follow red up, green down, white flat', async () => {
  const data = ledger();
  data.records[0].prediction = 'down';
  data.records[1].prediction = 'flat';
  const {request} = transport(data);
  const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request});
  assert.match(result.text, /初判 🟢 跌  09:45 3010\.00（\+0\.33%）/);
  assert.match(result.text, /确认 ⚪ 平/);
});

test('no-verdict index renders the unavailable header and never prints undefined', async () => {
  const {request} = transport(settledLedger());
  const result = await run('settle', {now: clock('15:09:00'), readToken: async () => 'test-token', request});
  assert.match(result.text, /⚠️ 上证指数  sh000001/);
  assert.match(result.text, /⚠️ 中证1000  sh000852/);
  assert.doesNotMatch(result.text, /undefined/);
});

test('an unknown frozen direction is refused upstream, so no label can render as undefined', async () => {
  const data = ledger();
  data.records[0].prediction = 'sideways';
  const {request} = transport(data);
  const result = await run('initial', {now: clock(), readToken: async () => 'test-token', request});
  assert.equal(result.code, 1);
  assert.match(result.text, /STAGING BLOCKER/);
  assert.doesNotMatch(result.text, /undefined|sideways/);
});
