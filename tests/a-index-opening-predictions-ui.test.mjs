import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { predictOpening as predictV1, PHASES as phasesV1 } from '../src/lib/a-index-opening-predictions-v1.js';
import { predictOpening as predictV2, PHASES as phasesV2 } from '../src/lib/a-index-opening-predictions.js';

function frozenRecord(version, phase, date = '2026-11-30', close = 101) {
  const config = (version === 'opening-momentum-v1' ? phasesV1 : phasesV2)[phase];
  const bars = Array.from({ length: config.count }, (_, i) => {
    const minute = 570 + (i + 1) * 5;
    return { time: `${String(Math.floor(minute / 60)).padStart(2, '0')}:${String(minute % 60).padStart(2, '0')}`,
      open: 100, high: Math.max(102, close), low: 99, close };
  });
  const result = (version === 'opening-momentum-v1' ? predictV1 : predictV2)({ previousClose: 100, bars }, phase);
  return { date, symbol: 'sh000001', name: '上证指数', phase, ...result, status: 'frozen',
    frozen_at: `${date}T${config.start}:01+08:00`, evidence_hash: 'a'.repeat(64), actual: null, hit: null };
}

function v2Payload() {
  return { ...structuredClone(data), rule: { version: 'opening-momentum-v2' },
    records: ['initial', 'confirm', 'final'].map((phase, i) => frozenRecord('opening-momentum-v2', phase, '2026-11-30', 102 + i)),
    summary: ['sh000001', 'sh000852'].flatMap(symbol => ['initial', 'confirm', 'final'].map(phase => ({ ...data.summary[0], symbol, phase }))) };
}

test('page exposes a separate dated durable ledger with rule and audit contract',async()=>{const page=await readFile(new URL('../src/pages/a-compass/opening.astro',import.meta.url),'utf8');for(const text of ['data-predictions','data-prediction-date','data-prediction-records','data-prediction-summary','data-prediction-daily','createPredictionApp','±0.20%','预测覆盖率'])assert.ok(page.includes(text),text);});

test('page exposes only the current v2 view and keeps legacy storage out of the display', async () => {
  const page = await readFile(new URL('../src/pages/a-compass/opening.astro', import.meta.url), 'utf8');
  assert.match(page, /开盘八法 · 当前版/);
  assert.doesNotMatch(page, /data-opening-replay-v1|data-prediction-version|opening-momentum-v1/);
  assert.doesNotMatch(page, /查看开盘动量 v1|旧版历史回算|四组/);
});

test('current page works without a version selector and reports daily hits separately from coverage', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture();
  delete nodes.version;
  nodes.daily = node();
  const next = v2Payload();
  const actual = { direction: 'up', change_pct: 1, close: 101, previous_close: 100, settled_at: '2026-11-30T15:09:00+08:00' };
  next.records[0] = { ...next.records[0], status: 'missing', reason: '未按时冻结', prediction: null, actual };
  Object.assign(next.records[1], { actual, hit: true });
  const calls = [];
  const app = createPredictionApp(root, async url => {
    calls.push(url);
    // Default load returns the newest date only; a dated request returns that date's rows (none here).
    return Response.json(new URL(url, 'https://ledger.test').searchParams.has('date') ? { ...next, records: [] } : next);
  });
  await app.refresh();
  assert.deepEqual(calls, ['/api/public/v1/a-index-opening-predictions?latest=1']);
  assert.match(words(nodes.daily), /当日准确率 100\.00%（1\/1）.*缺失 1.*待结算 1/);
  assert.match(words(nodes.records), /未按时冻结.*预测 涨.*实际 涨.*命中.*查看证据/);
  assert.doesNotMatch(words(nodes.records), /当日准确率/);
  assert.ok(nodes.records.children[0].children[2].children.some(n => n.tag === 'details' && n.children[0]?.textContent === '查看证据'));
  nodes.date.value = '2026-11-27';
  nodes.date.handlers.change();
  for (let i = 0; i < 3; i++) await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(calls.at(-1), '/api/public/v1/a-index-opening-predictions?date=2026-11-27');
  assert.match(words(nodes.daily), /当日准确率 —（0\/0）/);
});

test('same-tone confirm folds its commentary to one line while the first phase stays open', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture();
  delete nodes.version;
  nodes.daily = node();
  const next = v2Payload();
  next.records = [frozenRecord('opening-momentum-v2', 'initial', '2026-11-30', 102), frozenRecord('opening-momentum-v2', 'confirm', '2026-11-30', 102)];
  next.summary = next.summary.filter(row => row.symbol === 'sh000001' && ['initial', 'confirm'].includes(row.phase));
  const app = createPredictionApp(root, async () => Response.json(next));
  await app.refresh();
  const [initialRow, confirmRow] = nodes.records.children[0].children.slice(1);
  const initialBox = initialRow.children.find(n => n.className === 'prediction-commentary');
  const confirmBox = confirmRow.children.find(n => n.className === 'prediction-commentary');
  assert.equal(initialBox.open, true);
  assert.equal(confirmBox.open, false);
  assert.match(confirmBox.children[0].textContent, /^维持初判阶段的.+判断。$/);
});

test('duplicate frozen slots invalidate the daily score and clear the previously displayed result', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture();
  delete nodes.version;
  nodes.daily = node();
  const next = v2Payload();
  const app = createPredictionApp(root, async () => Response.json(next));
  await app.refresh();
  assert.match(nodes.daily.textContent, /待结算 3/);
  next.records.push(next.records[0]);
  await app.refresh();
  assert.match(nodes.status.textContent, /UNAVAILABLE.*重复/);
  assert.equal(nodes.daily.textContent, '');
  assert.equal(nodes.records.children.length, 0);
  assert.equal(nodes.summary.children.length, 0);
});

test('rejects non-string phase, symbol and date identifiers before daily counts', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  for (const field of ['phase', 'symbol', 'date']) {
    const { root, nodes } = fixture();
    delete nodes.version;
    nodes.daily = node();
    const next = v2Payload();
    next.records.push({ ...next.records[0], [field]: [next.records[0][field]] });
    const app = createPredictionApp(root, async () => Response.json(next));
    await app.refresh();
    assert.match(nodes.status.textContent, /UNAVAILABLE.*标识/, field);
    assert.equal(nodes.daily.textContent, '');
    assert.equal(nodes.records.children.length, 0);
  }
});

test('keeps malformed or inconsistent settlements out of daily and row-level hits', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture();
  delete nodes.version;
  nodes.daily = node();
  const next = v2Payload();
  const actual = { direction: 'up', close: 101, previous_close: 100, change_pct: 1, settled_at: '2026-11-30T15:09:00+08:00' };
  Object.assign(next.records[0], { actual: {}, hit: true });
  Object.assign(next.records[1], { actual, hit: true });
  Object.assign(next.records[2], { actual, hit: false });
  const app = createPredictionApp(root, async () => Response.json(next));
  await app.refresh();
  assert.match(nodes.daily.textContent, /当日准确率 100\.00%（1\/1）.*无法计分 2/);
  const rows = nodes.records.children[0].children.slice(1);
  assert.match(words(rows[0]), /实际 UNAVAILABLE/);
  assert.match(words(rows[2]), /实际 涨.*计分证据待核验/);
  assert.doesNotMatch(words(rows[0]) + words(rows[2]), /命中/);
});

test('daily live region is present before its first update', async () => {
  const page = await readFile(new URL('../src/pages/a-compass/opening.astro', import.meta.url), 'utf8');
  assert.match(page, /data-prediction-daily aria-live="polite"/);
  assert.doesNotMatch(page, /\.prediction-daily:empty\s*\{[^}]*(?:display:\s*none|visibility:\s*hidden)/);
});

test('page leads with the current ledger and folds replay, cumulative statistics and auxiliary charts', async () => {
  const page = await readFile(new URL('../src/pages/a-compass/opening.astro', import.meta.url), 'utf8');
  for (const text of ['2026-11-30-v2.json', '09:45 初判', '10:00 确认', '11:00 终判', '09:46–09:49', '10:01–10:04', '11:01–11:04', 'period_bars', 'period_minutes']) assert.ok(page.includes(text), text);
  assert.ok(page.indexOf('data-predictions') < page.indexOf('data-opening-replay-v2'));
  assert.match(page, /<details class="prediction-ledger card" data-opening-replay data-opening-replay-v2>/);
  assert.match(page, /<details class="prediction-summary">/);
  assert.match(page, /<details class="opening-method card">\s*<summary>分时图与突破观察/);
  assert.doesNotMatch(page, /两指数、两阶段分别统计|10:30 确认|首小时看突破/);
  assert.match(page, /nth-child\(2\)[^}]+left: 17\.33%/);
  assert.match(page, /nth-child\(3\)[^}]+left: 33\.67%/);
});

test('README documents v2 effective date, three anchored periods and isolated legacy denominators', async () => {
  const readme = await readFile(new URL('../README.md', import.meta.url), 'utf8');
  for (const text of ['opening-momentum-v2', '?version=opening-momentum-v1', '2026-11-30', '09:45', '10:00', '11:00', '3 / 6 / 18', '六组', '四组', '2026-11-30-v2.json']) assert.ok(readme.includes(text), text);
});

function node(tag) { return {tag,children:[],textContent:'',value:'',disabled:false,handlers:{},attributes:{},append(...v){this.children.push(...v);},replaceChildren(...v){this.children=v;},setAttribute(k,v){this.attributes[k]=v;},addEventListener(k,v){this.handlers[k]=v;}}; }
function fixture(version='opening-momentum-v1') {const nodes=Object.fromEntries(['version','date','records','summary','status','refresh'].map(k=>[k,node()]));nodes.version.value=version;return {nodes,root:{ownerDocument:{createElement:node},querySelector:s=>nodes[s.match(/data-prediction-(\w+)/)[1]]}};}
const words=n=>[n.textContent,...n.children.map(words)].join(' ');

const rising = Array.from({length:18}, (_, i) => 101 + i);
function tape(phase, closes, date = '2026-11-30', prev = 100) {
  const config = phasesV2[phase];
  const row = frozenRecord('opening-momentum-v2', phase, date);
  const bars = closes.slice(0, config.count).map((close, i) => {
    const open = closes[i - 1] ?? 100.5;
    const minute = 575 + i * 5;
    const time = `${String(Math.floor(minute / 60)).padStart(2, '0')}:${String(minute % 60).padStart(2, '0')}`;
    return { time, open, close, high: Math.max(open, close) + (i === 2 ? 2 : .5), low: Math.min(open, close) - .2 };
  });
  return { ...row, ...predictV2({previousClose: prev, bars}, phase) };
}

test('three-stage UI leads with cutoff-only narratives and preserves the scored model separately', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture('opening-momentum-v2');
  const prices = [101, 102, 103, 102, 101, 99, ...Array(12).fill(99)];
  const records = [tape('initial', prices), tape('confirm', prices), tape('final', rising, '2026-11-27')];
  records[1].actual = {direction:'up', change_pct:79, close:179, settled_at:'2026-11-30T15:09:00+08:00'};
  records[1].hit = false;
  const app = createPredictionApp(root, async () => Response.json({...v2Payload(), records}));
  await app.refresh();
  const [initial, confirm, final] = nodes.records.children[0].children.slice(1);
  assert.match(words(initial), /主看震荡偏强.*三高盘.*上影拉长.*今日定调/);
  assert.match(words(confirm), /主看冲高回吐、震荡偏空.*由偏强转为偏弱.*跌回开盘线下方/);
  assert.match(words(confirm), /预测 跌.*实际 涨 79\.00%.*未命中/);
  assert.doesNotMatch(words(confirm).split('预测 跌')[0], /179|79\.00%|放量|缩量|概率/);
  assert.doesNotMatch(words(final), /主看/);
  nodes.date.value = '2026-11-27';
  nodes.date.handlers.change();
  assert.match(words(nodes.records), /11:00 终判.*午后主看/);
  assert.doesNotMatch(words(nodes.records), /由偏强转为偏弱/);
});

test('revised frozen prefixes are disclosed instead of attributed solely to market movement', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture('opening-momentum-v2');
  const initial = tape('initial', rising);
  const confirm = tape('confirm', [100.6, 100.7, 100.8, 101, 102, 103]);
  const app = createPredictionApp(root, async () => Response.json({...v2Payload(), records:[initial, confirm]}));
  await app.refresh();
  const text = words(nodes.records);
  assert.match(text, /早段行情有修订.*按本阶段证据研判/);
  assert.doesNotMatch(text, /维持初判|初判由/);
});

test('three high closes with falling highs retain the conflict and wait for a breakout', async () => {
  const { openingCommentary } = await import('../src/lib/a-index-opening-commentary.js');
  const input = tape('initial', rising);
  input.evidence.bars.forEach((bar, i) => { bar.high = 109 - i; });
  const result = openingCommentary(input);
  assert.equal(result.tone, 'mixed');
  assert.match(result.evidence, /三高盘.*收盘逐级抬升.*高点却逐级下移/);
  assert.match(result.watch, /109点.*偏强.*跌破.*偏弱/);
  assert.equal(openingCommentary({...input, evidence:{bars:input.evidence.bars.slice(0, 2)}}), null);
});

test('monotonic selloff reports lower price structure and treats a rebound as conditional', async () => {
  const { openingCommentary } = await import('../src/lib/a-index-opening-commentary.js');
  const input = tape('initial', [103, 102, 101], '2026-11-30', 104);
  input.evidence.bars.forEach((bar, i) => Object.assign(bar, { open: 104-i, high: 104-i, low: 103-i }));
  const result = openingCommentary(input);
  assert.equal(result.tone, 'down');
  assert.match(result.headline, /重心下移、震荡偏空/);
  assert.doesNotMatch(result.headline + result.evidence, /反抽|冲高/);
  assert.match(result.watch, /若反抽受制于/);
});

test('v2 final commentary calls the preceding 10:00 stage 确认', async () => {
  const { openingCommentary } = await import('../src/lib/a-index-opening-commentary.js');
  const result = openingCommentary(tape('final', rising), tape('confirm', rising));
  assert.match(result.transition, /维持确认阶段/);
  assert.doesNotMatch(result.transition, /修正/);
});

test('selects v2 three-phase ledger and switches to separately queried v1 history with version-specific labels', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture('');
  const v2 = v2Payload();
  const calls = [];
  const app = createPredictionApp(root, async url => { calls.push(url); return Response.json(url.includes('opening-momentum-v1') ? data : v2); });
  await app.refresh();
  assert.equal(nodes.version.value, 'opening-momentum-v2');
  assert.equal(calls[0], '/api/public/v1/a-index-opening-predictions');
  assert.match(words(nodes.records), /09:45 初判.*10:00 确认.*11:00 终判/);
  assert.equal(nodes.summary.children.length, 7);
  assert.match(nodes.status.textContent, /opening-momentum-v2/);
  assert.doesNotMatch(words(nodes.records), /10:30/);
  nodes.version.value = 'opening-momentum-v1';
  await nodes.version.handlers.change();
  assert.equal(calls.at(-1), '/api/public/v1/a-index-opening-predictions?version=opening-momentum-v1');
  assert.match(words(nodes.records), /10:30 旧版修正/);
  assert.doesNotMatch(words(nodes.records), /10:00 确认|11:00 终判|104/);
  assert.match(nodes.status.textContent, /opening-momentum-v1/);
  assert.equal(nodes.summary.children.length, 2);
});
test('rejects mixed-version phase groups before rendering accuracy', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture();
  const app = createPredictionApp(root, async () => Response.json({ ...data, summary: [...data.summary, { ...data.summary[0], phase: 'final' }] }));
  await app.refresh();
  assert.match(nodes.status.textContent, /UNAVAILABLE.*规则版本/);
  assert.equal(nodes.summary.children.length, 0);
});

test('latest version switch wins across v2 to v1 to v2 pending responses', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture('');
  const replies = [];
  const app = createPredictionApp(root, () => new Promise(resolve => replies.push(resolve)));
  const first = app.refresh();
  nodes.version.value = 'opening-momentum-v1';
  const legacy = nodes.version.handlers.change();
  nodes.version.value = 'opening-momentum-v2';
  const latest = nodes.version.handlers.change();
  const current = { ...data, rule: { version: 'opening-momentum-v2' }, records: [], summary: [] };
  replies[2](Response.json(current));
  await latest;
  replies[1](Response.json(data));
  await legacy;
  replies[0](Response.json({ ...current, dates: ['2026-11-26'] }));
  await first;
  assert.equal(nodes.date.value, '2026-11-30');
  assert.match(nodes.status.textContent, /opening-momentum-v2/);
});

const data={status:'ok',rule:{version:'opening-momentum-v1',threshold_pct:0.2},dates:['2026-11-30','2026-11-27'],records:[{date:'2026-11-30',symbol:'sh000001',name:'上证指数',phase:'initial',cutoff:'09:45',status:'missing',prediction:null,reason:'初判接口故障',actual:null,hit:null},{...frozenRecord('opening-momentum-v1','confirm'),frozen_at:'2026-11-30T10:32:01+08:00',actual:{direction:'down',change_pct:-0.4,close:99.6,settled_at:'2026-11-30T15:09:00+08:00'},hit:false},{...frozenRecord('opening-momentum-v1','initial','2026-11-27',100),symbol:'sh000852',name:'中证1000'}],summary:[{symbol:'sh000001',phase:'confirm',expected:1,frozen:1,missing:0,settled:1,hits:0,accuracy:0,coverage:100}]};

test('v2 envelope carrying genuine v1 confirm is unavailable and clears previously rendered scores', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture('opening-momentum-v2');
  let next = v2Payload();
  const app = createPredictionApp(root, async () => Response.json(next));
  await app.refresh();
  assert.match(words(nodes.records), /10:00 确认/);
  const legacy = frozenRecord('opening-momentum-v1', 'confirm');
  legacy.frozen_at = '2026-11-30T10:32:00+08:00';
  legacy.actual = { direction: 'up', change_pct: 1, close: 101 };
  legacy.hit = true;
  next = { ...next, records: [legacy], summary: [{ ...data.summary[0], accuracy: 100, hits: 1 }] };
  await app.refresh();
  assert.match(nodes.status.textContent, /UNAVAILABLE/);
  assert.equal(nodes.records.children.length, 0);
  assert.equal(nodes.summary.children.length, 0);
});

test('each selected phase rejects early, end-boundary, wrong-day and timezone-free freeze stamps', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  for (const version of ['opening-momentum-v1', 'opening-momentum-v2']) {
    const phases = version.endsWith('v1') ? phasesV1 : phasesV2;
    for (const [phase, config] of Object.entries(phases)) {
      for (const frozen_at of [`2026-11-30T${config.cutoff}:59+08:00`, `2026-11-30T${config.end}:00+08:00`, `2026-11-27T${config.start}:30+08:00`, `2026-11-30T${config.start}:30`, 'invalid']) {
        const { root, nodes } = fixture(version);
        const row = { ...frozenRecord(version, phase), frozen_at };
        const app = createPredictionApp(root, async () => Response.json({ ...data, rule: { version }, records: [row] }));
        await app.refresh();
        assert.match(nodes.status.textContent, /UNAVAILABLE/, `${version}/${phase}/${frozen_at}`);
        assert.equal(nodes.records.children.length, 0);
        assert.equal(nodes.summary.children.length, 0);
      }
    }
  }
});

for (const [name, mutate] of [
  ['legacy 12 raw bars under v2 confirm cutoff', row => { row.evidence.bars = frozenRecord('opening-momentum-v1', 'confirm').evidence.bars; }],
  ['truncated raw bars', row => { row.evidence.bars.pop(); }],
  ['raw slot substitution', row => { row.evidence.bars[1].time = '09:45'; }],
  ['raw OHLC inconsistency', row => { row.evidence.bars[0].high = 99; }],
  ['non-finite raw price', row => { row.evidence.bars[0].low = null; }],
  ['missing period bars', row => { delete row.evidence.period_bars; }],
  ['wrong 10m period end', row => { row.evidence.period_bars[0].time = '09:35'; }],
  ['wrong aggregate first open', row => { row.evidence.period_bars[0].open += 1; }],
  ['wrong aggregate high', row => { row.evidence.period_bars[0].high += 1; }],
  ['wrong aggregate low', row => { row.evidence.period_bars[0].low -= 1; }],
  ['wrong aggregate last close', row => { row.evidence.period_bars[0].close += 1; }],
  ['four aggregate bars', row => { row.evidence.period_bars.push(row.evidence.period_bars[2]); }],
  ['wrong pattern label', row => { row.evidence.pattern.label = '三低盘'; }],
  ['wrong pattern directions', row => { row.evidence.pattern.directions[0] = 'down'; }],
  ['wrong cutoff price', row => { row.cutoff_price += 1; }],
  ['wrong prediction', row => { row.prediction = 'down'; }],
]) {
  test(`v2 confirm rejects ${name} before rendering records or statistics`, async () => {
    const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
    const { root, nodes } = fixture('opening-momentum-v2');
    const next = v2Payload();
    next.records = [next.records[1]];
    mutate(next.records[0]);
    const app = createPredictionApp(root, async () => Response.json(next));
    await app.refresh();
    assert.match(nodes.status.textContent, /UNAVAILABLE/);
    assert.equal(nodes.records.children.length, 0);
    assert.equal(nodes.summary.children.length, 0);
  });
}

test('all v1 and v2 phases accept exact start and final millisecond in UTC while rejecting incomplete evidence and missing cutoff drift', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  for (const version of ['opening-momentum-v1', 'opening-momentum-v2']) {
    const phases = version.endsWith('v1') ? phasesV1 : phasesV2;
    for (const [phase, config] of Object.entries(phases)) {
      const original = frozenRecord(version, phase);
      for (const frozen_at of [new Date(`${original.date}T${config.start}:00+08:00`).toISOString(), new Date(Date.parse(`${original.date}T${config.end}:00+08:00`) - 1).toISOString()]) {
        const { root, nodes } = fixture(version);
        const app = createPredictionApp(root, async () => Response.json({ ...data, rule: { version }, records: [{ ...original, frozen_at }] }));
        await app.refresh();
        assert.doesNotMatch(nodes.status.textContent, /UNAVAILABLE/);
        assert.match(words(nodes.records), /预测 涨/);
      }
      for (const mutate of [
        row => row.evidence.bars.pop(),
        row => row.evidence.bars.push({ ...row.evidence.bars.at(-1) }),
        row => { row.evidence.pattern.directions = []; },
        row => { row.status = 'missing'; row.cutoff = '12:00'; },
      ]) {
        const { root, nodes } = fixture(version);
        const row = structuredClone(original);
        mutate(row);
        const app = createPredictionApp(root, async () => Response.json({ ...data, rule: { version }, records: [row] }));
        await app.refresh();
        assert.match(nodes.status.textContent, /UNAVAILABLE/, `${version}/${phase}`);
        assert.equal(nodes.records.children.length, 0);
        assert.equal(nodes.summary.children.length, 0);
      }
    }
  }
});

test('shows frozen prediction, actual result, missing reason and cumulative denominators without treating missing as flat', async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js'); const {root,nodes}=fixture();const calls=[];const app=createPredictionApp(root,async(url)=>{calls.push(url);return Response.json(data);});await app.refresh();assert.equal(calls.length,1);assert.equal(calls[0],'/api/public/v1/a-index-opening-predictions?version=opening-momentum-v1');assert.equal(nodes.date.value,'2026-11-30');assert.match(words(nodes.records),/09:45.*缺失.*初判接口故障/);assert.match(words(nodes.records),/10:30.*预测.*涨.*实际.*跌.*未命中/);assert.match(words(nodes.records),/结算.*15:09:00.*收盘.*99\.6/);assert.match(words(nodes.records),/10:32:01/);assert.match(words(nodes.records),/证据.*aaaaaaaa/);assert.match(words(nodes.summary),/0\.00%.*0\/1.*覆盖率.*100\.00%.*有效预测.*1.*缺失.*0/);nodes.date.value='2026-11-27';await nodes.date.handlers.change();assert.match(words(nodes.records),/中证1000.*预测.*平.*待结算/);assert.doesNotMatch(words(nodes.records),/初判接口故障/);});

test('date-specific score changes while cumulative remains and actual colors independently',async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js');const {root,nodes}=fixture();const both={...data,records:[...data.records,{...data.records[1],date:'2026-11-27',frozen_at:'2026-11-27T10:32:01+08:00',actual:{direction:'up',change_pct:1,close:101},hit:true}]};const app=createPredictionApp(root,async()=>Response.json(both));await app.refresh();assert.match(words(nodes.records),/当日准确率.*0\.00%.*0\/1/);const flatten=n=>[n,...n.children.flatMap(flatten)];const actual=flatten(nodes.records).find(n=>n.textContent.startsWith('实际 跌'));assert.equal(actual.className,'prediction-verdict down');nodes.date.value='2026-11-27';nodes.date.handlers.change();assert.match(words(nodes.records),/当日准确率.*100\.00%.*1\/1/);assert.match(words(nodes.summary),/累计/);});

test('UTC backend timestamps render as Beijing clock with timezone label',async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js');const {root,nodes}=fixture();const app=createPredictionApp(root,async()=>Response.json({...data,records:[{...data.records[1],frozen_at:'2026-11-30T02:32:01.000Z',actual:{...data.records[1].actual,settled_at:'2026-11-30T07:09:00.000Z'}}]}));await app.refresh();assert.match(words(nodes.records),/冻结 2026-11-30 10:32:01 北京时间/);assert.match(words(nodes.records),/结算 2026-11-30 15:09:00 北京时间/);});

test('empty initialized ledger displays zero-sample state without inventing predictions',async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js');const {root,nodes}=fixture();const app=createPredictionApp(root,async()=>Response.json({...data,dates:[],records:[],summary:[]}));await app.refresh();assert.equal(nodes.date.disabled,true);assert.match(nodes.status.textContent,/等待首个交易阶段记录.*有效样本 0/);assert.doesNotMatch(words(nodes.records),/预测 涨|预测 跌|预测 平/);});

test('preserves public history when market snapshot is down and clears ledger on failed refresh',async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js');const {root,nodes}=fixture();let ok=true;const app=createPredictionApp(root,async()=>ok?Response.json(data):Response.json({status:'UNAVAILABLE',reason:'台账数据库暂不可用'},{status:503}));await app.refresh();ok=false;await app.refresh();assert.match(nodes.status.textContent,/UNAVAILABLE.*台账数据库暂不可用/);assert.equal(nodes.records.children.length,0);assert.equal(nodes.summary.children.length,0);});

test('legacy v1 refresh with a daily control accepts multi-date records without a date request', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture();
  nodes.daily = node();
  nodes.date.value = '2026-11-30';
  const spanning = { ...data, records: [...data.records, { ...data.records[0], date: '2026-11-27' }] };
  const calls = [];
  const app = createPredictionApp(root, async url => { calls.push(url); return Response.json(spanning); });
  await app.refresh();
  assert.equal(calls.length, 1);
  assert.doesNotMatch(calls[0], /date=|latest=/);
  assert.doesNotMatch(nodes.status.textContent, /隔离/);
});

test('switching the rule version back to v2 requests the newest date, not the previously selected one', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture();
  nodes.daily = node();
  nodes.version.value = 'opening-momentum-v2';
  const calls = [];
  const app = createPredictionApp(root, async url => { calls.push(url); return Response.json(v2Payload()); });
  await app.refresh();
  nodes.date.value = '2026-11-27';
  nodes.version.value = 'opening-momentum-v1';
  await nodes.version.handlers.change();
  nodes.version.value = 'opening-momentum-v2';
  await nodes.version.handlers.change();
  assert.equal(calls.at(-1), '/api/public/v1/a-index-opening-predictions?latest=1');
});

test('a late response for an unloaded date cannot overwrite a date selected from the loaded ledger', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture();
  nodes.daily = node();
  nodes.version.value = 'opening-momentum-v2';
  let release;
  const held = new Promise(resolve => { release = resolve; });
  const stale = { ...v2Payload(), dates: ['2026-11-27'], records: [frozenRecord('opening-momentum-v2', 'initial', '2026-11-27', 100)] };
  const app = createPredictionApp(root, async url => {
    if (url.includes('date=2026-11-27')) { await held; return Response.json(stale); }
    return Response.json(v2Payload());
  });
  await app.refresh();
  nodes.date.value = '2026-11-27';
  nodes.date.handlers.change();
  nodes.date.value = '2026-11-30';
  nodes.date.handlers.change();
  release();
  await new Promise(resolve => setTimeout(resolve, 10));
  const shanghai = words(nodes.records.children[0]);
  assert.match(shanghai, /预测 涨/);
  assert.doesNotMatch(shanghai, /待阶段记录/);
});

