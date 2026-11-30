import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

test('page exposes a separate dated durable ledger with rule and audit contract',async()=>{const page=await readFile(new URL('../src/pages/a-compass/opening.astro',import.meta.url),'utf8');for(const text of ['data-predictions','data-prediction-date','data-prediction-records','data-prediction-summary','createPredictionApp','±0.20%','开盘动量 v1','预测覆盖率'])assert.ok(page.includes(text),text);});

test('page promotes v2 six-result replay while retaining folded v1 four-result history and explicit three-phase rules', async () => {
  const page = await readFile(new URL('../src/pages/a-compass/opening.astro', import.meta.url), 'utf8');
  for (const text of ['2026-11-30-v2.json', 'data-opening-replay-v2', 'data-opening-replay-v1', 'data-prediction-version', 'opening-momentum-v2', 'opening-momentum-v1', '09:45 初判', '10:00 确认', '11:00 终判', '2026-11-30 起生效', '09:46–09:49', '10:01–10:04', '11:01–11:04', '六组', '四组', '旧版 10:30', 'period_bars', 'period_minutes']) assert.ok(page.includes(text), text);
  assert.match(page, /<details[^>]+data-opening-replay-v1/);
  assert.doesNotMatch(page, /两指数、两阶段分别统计|10:30 确认|首小时看突破/);
  assert.match(page, /nth-child\(2\)[^}]+left: 17\.33%/);
  assert.match(page, /nth-child\(3\)[^}]+left: 33\.67%/);
});

test('README documents v2 effective date, three anchored periods and isolated legacy denominators', async () => {
  const readme = await readFile(new URL('../README.md', import.meta.url), 'utf8');
  for (const text of ['opening-momentum-v2', '?version=opening-momentum-v1', '2026-11-30', '09:45', '10:00', '11:00', '3 / 6 / 18', '六组', '四组', '2026-11-30-v2.json']) assert.ok(readme.includes(text), text);
});

function node() { return {children:[],textContent:'',value:'',disabled:false,handlers:{},attributes:{},append(...v){this.children.push(...v);},replaceChildren(...v){this.children=v;},setAttribute(k,v){this.attributes[k]=v;},addEventListener(k,v){this.handlers[k]=v;}}; }
function fixture(version='opening-momentum-v1') {const nodes=Object.fromEntries(['version','date','records','summary','status','refresh'].map(k=>[k,node()]));nodes.version.value=version;return {nodes,root:{ownerDocument:{createElement:node},querySelector:s=>nodes[s.match(/data-prediction-(\w+)/)[1]]}};}
const words=n=>[n.textContent,...n.children.map(words)].join(' ');

test('selects v2 three-phase ledger and switches to separately queried v1 history with version-specific labels', async () => {
  const { createPredictionApp } = await import('../src/lib/a-index-opening-predictions-ui.js');
  const { root, nodes } = fixture('');
  const v2 = { ...data, rule: { version: 'opening-momentum-v2' }, records: ['initial', 'confirm', 'final'].map((phase, i) => ({ ...data.records[1], phase, cutoff: ['09:45', '10:00', '11:00'][i], cutoff_price: 102 + i })), summary: ['sh000001', 'sh000852'].flatMap(symbol => ['initial', 'confirm', 'final'].map(phase => ({ ...data.summary[0], symbol, phase }))) };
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

const data={status:'ok',rule:{version:'opening-momentum-v1',threshold_pct:0.2},dates:['2026-11-30','2026-11-27'],records:[{date:'2026-11-30',symbol:'sh000001',name:'上证指数',phase:'initial',status:'missing',prediction:null,reason:'初判接口故障',actual:null,hit:null},{date:'2026-11-30',symbol:'sh000001',name:'上证指数',phase:'confirm',status:'frozen',prediction:'up',frozen_at:'2026-11-30T10:32:01+08:00',cutoff_price:101,previous_close:100,evidence_hash:'a'.repeat(64),actual:{direction:'down',change_pct:-0.4,close:99.6,settled_at:'2026-11-30T15:09:00+08:00'},hit:false},{date:'2026-11-27',symbol:'sh000852',name:'中证1000',phase:'initial',status:'frozen',prediction:'flat',frozen_at:'2026-11-27T09:47:00+08:00',actual:null,hit:null}],summary:[{symbol:'sh000001',phase:'confirm',expected:1,frozen:1,missing:0,settled:1,hits:0,accuracy:0,coverage:100}]};

test('shows frozen prediction, actual result, missing reason and cumulative denominators without treating missing as flat', async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js'); const {root,nodes}=fixture();const calls=[];const app=createPredictionApp(root,async(url)=>{calls.push(url);return Response.json(data);});await app.refresh();assert.equal(calls.length,1);assert.equal(calls[0],'/api/public/v1/a-index-opening-predictions?version=opening-momentum-v1');assert.equal(nodes.date.value,'2026-11-30');assert.match(words(nodes.records),/09:45.*缺失.*初判接口故障/);assert.match(words(nodes.records),/10:30.*预测.*涨.*实际.*跌.*未命中/);assert.match(words(nodes.records),/结算.*15:09:00.*收盘.*99\.6/);assert.match(words(nodes.records),/10:32:01/);assert.match(words(nodes.records),/证据.*aaaaaaaa/);assert.match(words(nodes.summary),/0\.00%.*0\/1.*覆盖率.*100\.00%.*有效预测.*1.*缺失.*0/);nodes.date.value='2026-11-27';await nodes.date.handlers.change();assert.match(words(nodes.records),/中证1000.*预测.*平.*待结算/);assert.doesNotMatch(words(nodes.records),/初判接口故障/);});

test('date-specific score changes while cumulative remains and actual colors independently',async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js');const {root,nodes}=fixture();const both={...data,records:[...data.records,{...data.records[1],date:'2026-11-27',actual:{direction:'up',change_pct:1,close:101},hit:true}]};const app=createPredictionApp(root,async()=>Response.json(both));await app.refresh();assert.match(words(nodes.records),/当日准确率.*0\.00%.*0\/1/);const flatten=n=>[n,...n.children.flatMap(flatten)];const actual=flatten(nodes.records).find(n=>n.textContent.startsWith('实际 跌'));assert.equal(actual.className,'prediction-verdict down');nodes.date.value='2026-11-27';nodes.date.handlers.change();assert.match(words(nodes.records),/当日准确率.*100\.00%.*1\/1/);assert.match(words(nodes.summary),/累计/);});

test('UTC backend timestamps render as Beijing clock with timezone label',async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js');const {root,nodes}=fixture();const app=createPredictionApp(root,async()=>Response.json({...data,records:[{...data.records[1],frozen_at:'2026-11-30T02:32:01.000Z',actual:{...data.records[1].actual,settled_at:'2026-11-30T07:09:00.000Z'}}]}));await app.refresh();assert.match(words(nodes.records),/冻结 2026-11-30 10:32:01 北京时间/);assert.match(words(nodes.records),/结算 2026-11-30 15:09:00 北京时间/);});

test('empty initialized ledger displays zero-sample state without inventing predictions',async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js');const {root,nodes}=fixture();const app=createPredictionApp(root,async()=>Response.json({...data,dates:[],records:[],summary:[]}));await app.refresh();assert.equal(nodes.date.disabled,true);assert.match(nodes.status.textContent,/等待首个交易阶段记录.*有效样本 0/);assert.doesNotMatch(words(nodes.records),/预测 涨|预测 跌|预测 平/);});

test('preserves public history when market snapshot is down and clears ledger on failed refresh',async()=>{const {createPredictionApp}=await import('../src/lib/a-index-opening-predictions-ui.js');const {root,nodes}=fixture();let ok=true;const app=createPredictionApp(root,async()=>ok?Response.json(data):Response.json({status:'UNAVAILABLE',reason:'台账数据库暂不可用'},{status:503}));await app.refresh();ok=false;await app.refresh();assert.match(nodes.status.textContent,/UNAVAILABLE.*台账数据库暂不可用/);assert.equal(nodes.records.children.length,0);assert.equal(nodes.summary.children.length,0);});
