import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {DatabaseSync} from 'node:sqlite';
import {createPredictionHandlers} from '../functions/api/public/v1/a-index-opening-predictions.js';
import {PHASES,RULE,predictOpening} from '../src/lib/a-index-opening-predictions.js';
const times=Array.from({length:18},(_,i)=>{const m=575+i*5;return `${String(Math.floor(m/60)).padStart(2,'0')}:${String(m%60).padStart(2,'0')}`;});
const day=()=>({previousClose:100,bars:times.map((time,i)=>({time,open:100+i,high:103+i,low:98+i,close:101+i})),close:500});
test('v2 has three 09:30-anchored periods and confirm preserves m5 plus three OHLC aggregates',()=>{
 assert.equal(RULE.version,'opening-momentum-v2');
 assert.deepEqual(PHASES,{initial:{cutoff:'09:45',start:'09:46',end:'09:49',count:3,period_minutes:5},confirm:{cutoff:'10:00',start:'10:01',end:'10:04',count:6,period_minutes:10},final:{cutoff:'11:00',start:'11:01',end:'11:04',count:18,period_minutes:30}});
 const result=predictOpening(day(),'confirm');
 assert.equal(result.cutoff_price,106);assert.equal(result.evidence.bars.length,6);
 assert.deepEqual(result.evidence.period_bars,[{time:'09:40',open:100,high:104,low:98,close:102},{time:'09:50',open:102,high:106,low:100,close:104},{time:'10:00',open:104,high:108,low:102,close:106}]);
 assert.deepEqual(result.evidence.pattern,{directions:['up','up','up'],label:'三高盘'});
});

async function fixture(t) {
 const sql=new DatabaseSync(':memory:');t.after(()=>sql.close());
 for(const name of ['0002_market_calendar.sql','0023_a_index_opening_predictions.sql','0024_a_index_opening_predictions_v2.sql']) {
  const content=await readFile(new URL('../migrations/'+name,import.meta.url),'utf8').catch(()=>null);
  assert.ok(content,`explicit migration ${name}`);sql.exec(content);
 }
 const DB={prepare(query){const stmt=sql.prepare(query);const bind=(...args)=>({all:async()=>({results:stmt.all(...args)}),first:async()=>stmt.get(...args)||null,run:async()=>({success:true,meta:{changes:Number(stmt.run(...args).changes)}})});return {...bind(),bind};},async batch(rows){sql.exec('BEGIN');try{const out=[];for(const row of rows)out.push(await row.run());sql.exec('COMMIT');return out;}catch(e){sql.exec('ROLLBACK');throw e;}}};
 sql.prepare("INSERT INTO market_calendar(market,trade_date,is_open,source) VALUES ('CN_A','2026-11-30',1,'test')").run();
 return {sql,DB};
}
const route='https://example.test/api/public/v1/a-index-opening-predictions';
const post=(DB,phase)=>({env:{DB,LOW_CHIP_SYNC_TOKEN:'secret'},request:new Request(route,{method:'POST',headers:{authorization:'Bearer secret'},body:JSON.stringify({phase})})});
test('v2 late final audit creates six missing rows in a separate immutable ledger',async t=>{
 const {sql,DB}=await fixture(t);
 const handler=createPredictionHandlers({now:()=>Date.parse('2026-11-30T11:05:00+08:00'),snapshot:()=>{throw Error('late source');}});
 const response=await handler.onRequestPost(post(DB,'final'));assert.equal(response.status,200);const body=await response.json();
 assert.equal(body.rule.version,'opening-momentum-v2');assert.deepEqual(body.phases,PHASES);assert.equal(body.effective_date,'2026-11-30');assert.equal(body.records.length,6);assert.equal(body.summary.length,6);
 assert.ok(body.records.every(r=>r.status==='missing'&&r.actual===null));
 assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_predictions').get().n,0);
 assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_predictions_v2').get().n,6);
 assert.throws(()=>sql.exec("UPDATE a_index_opening_predictions_v2 SET status='frozen'"),/immutable/);
 assert.throws(()=>sql.exec('DELETE FROM a_index_opening_predictions_v2'),/immutable/);
 const get=await handler.onRequestGet({env:{DB},request:new Request(route+'?date=2026-11-30&version=opening-momentum-v2')});assert.equal(get.status,200);assert.deepEqual((await get.json()).records,body.records);
});

test('v2 aggregate pattern tracks three period closes and flat edges while ignoring later data',()=>{
 const input=day();input.bars[1].close=102;input.bars[3].close=99;input.bars[5].close=100;input.bars.forEach(b=>b.low=90);
 assert.deepEqual(predictOpening(input,'confirm').evidence.pattern,{directions:['up','down','up'],label:'转折两点高盘'});
 const before=predictOpening(input,'confirm');input.bars[6]={time:'invalid'};input.close=null;assert.deepEqual(predictOpening(input,'confirm'),before);
 for(const phase of ['initial','confirm','final']) {
  const flat=day();flat.bars.forEach(b=>Object.assign(b,{open:100,high:100.2,low:99.8,close:100}));
  assert.deepEqual(predictOpening(flat,phase).evidence.pattern,{directions:['flat','flat','flat'],label:'含平'});
  for(const mutate of [d=>d.bars.splice(PHASES[phase].count-1,1),d=>d.bars[1].time='09:35',d=>d.bars[1].low=200]){const bad=day();mutate(bad);assert.throws(()=>predictOpening(bad,phase));}
 }
});
test('v2 API freezes three stages and settles six rows while legacy bytes and lifetime statistics survive',async t=>{
 const {sql,DB}=await fixture(t);const v1=await import('../src/lib/a-index-opening-predictions-v1.js');const {createHash}=await import('node:crypto');
 for(const index of v1.INDICES)for(const phase of ['initial','confirm']) {
  const prediction=v1.predictOpening(day(),phase);const stamp=phase==='initial'?'09:47:00':'10:32:00';
  const evidence={...prediction.evidence,quoteAt:`2026-11-30T${stamp}+08:00`,source:'腾讯行情'};
  const record={date:'2026-11-30',...index,phase,...prediction,evidence,evidence_hash:createHash('sha256').update(JSON.stringify(evidence)).digest('hex'),frozen_at:`2026-11-30T${stamp}+08:00`,status:'frozen',reason:null,actual:null,hit:null};
  sql.prepare('INSERT INTO a_index_opening_predictions VALUES (?,?,?,?,?)').run(record.date,index.symbol,phase,'frozen',JSON.stringify(record));
 }
 const original=sql.prepare('SELECT * FROM a_index_opening_predictions ORDER BY symbol,phase').all();
 let time='09:47:00',source=0;
 const handler=createPredictionHandlers({now:()=>Date.parse(`2026-11-30T${time}+08:00`),snapshot:async()=>{source++;return Response.json({source:'腾讯行情',indices:v1.INDICES.map(index=>({...index,quoteAt:`2026-11-30T${time}+08:00`,days:[{...day(),date:'2026-11-30'}]}))});}});
 for(const [phase,stamp,count] of [['initial','09:47:00',2],['confirm','10:02:00',4],['final','11:02:00',6],['settle','15:09:00',6]]) {
  time=stamp;const res=await handler.onRequestPost(post(DB,phase));assert.equal(res.status,200);const body=await res.json();assert.equal(body.records.length,count);
  if(phase==='settle')assert.ok(body.records.every(r=>r.actual?.close===500&&r.hit===true));
  else assert.ok(body.records.filter(r=>r.phase===phase).every(r=>r.evidence.bars.length===PHASES[phase].count&&r.evidence.period_bars.length===3));
 }
 assert.equal(source,4);assert.deepEqual(sql.prepare('SELECT * FROM a_index_opening_predictions ORDER BY symbol,phase').all(),original);
 const futureHandler=createPredictionHandlers({now:()=>Date.parse('2026-12-01T11:05:00+08:00')});
 const futureLegacy=await futureHandler.onRequestGet({env:{DB},request:new Request(route+'?date=2026-11-30&version=opening-momentum-v1')});assert.equal(futureLegacy.status,200,'retired v1 never expects future slots');
 const legacy=await handler.onRequestGet({env:{DB},request:new Request(route+'?date=2026-11-30&version=opening-momentum-v1')});assert.equal(legacy.status,200);const body=await legacy.json();assert.equal(body.records.length,4);assert.equal(body.summary.length,4);assert.equal(body.rule.version,'opening-momentum-v1');
 assert.ok(body.records.filter(r=>r.phase==='confirm').every(r=>r.cutoff==='10:30'&&r.evidence.bars.length===12));
 sql.prepare('INSERT INTO a_index_opening_settlements VALUES (?,?,?,?)').run('2026-11-30','sh000001','initial','{}');
 for(const table of ['a_index_opening_predictions','a_index_opening_predictions_v2','a_index_opening_settlements','a_index_opening_settlements_v2']) for(const op of ['DELETE FROM','UPDATE'])assert.throws(()=>sql.exec(op==='UPDATE'?`UPDATE ${table} SET trade_date='2000-01-01'`:`DELETE FROM ${table}`),/immutable/);
});

test('v2 260-day backlog plus today stays under 50 D1 calls with bounded verified chunks',async t=>{
 const {sql,DB}=await fixture(t);sql.exec('DELETE FROM market_calendar');
 const dates=[];for(let ms=Date.parse('2026-11-30');dates.length<261;ms+=86400000)if(new Date(ms).getUTCDay()%6!==0)dates.push(new Date(ms).toISOString().slice(0,10));
 for(const date of dates)sql.prepare("INSERT INTO market_calendar(market,trade_date,is_open,source) VALUES ('CN_A',?,1,'test')").run(date);
 let calls=0,inBatch=false;const batches=[];const count=()=>{if(!inBatch&&++calls>50)throw Error('budget');};
 const wrapped={prepare(q){const st=DB.prepare(q);const wrap=x=>Object.fromEntries(['all','first','run'].map(k=>[k,async()=>{count();return x[k]();}]));return {...wrap(st),bind:(...a)=>wrap(st.bind(...a))};},async batch(rows){count();batches.push(rows.length);inBatch=true;try{return await DB.batch(rows);}finally{inBatch=false;}}};
 const current=dates.at(-1);const handler=createPredictionHandlers({now:()=>Date.parse(`${current}T11:05:00+08:00`)});
 const response=await handler.onRequestPost(post(wrapped,'final'));assert.equal(response.status,200);const body=await response.json();assert.equal(body.records.length,6);assert.equal(body.summary.reduce((n,r)=>n+r.expected,0),261*6);assert.ok(calls<=50);assert.ok(batches.every(n=>n<=80));t.diagnostic(`v2 missing backlog ${calls} calls, ${batches.length} chunks`);
 calls=0;const get=await handler.onRequestGet({env:{DB:wrapped},request:new Request(route)});assert.equal(get.status,200);assert.equal((await get.json()).records.length,360);assert.ok(calls<=50);
});
test('v2 source identity, future quotes, aggregate gaps and end-of-window race withhold frozen rows',async t=>{
 for(const [phase,time] of [['initial','09:47:00'],['confirm','10:02:00'],['final','11:02:00']]) for(const mutation of ['future','gap','duplicate','source','crossing']) {
  const {sql,DB}=await fixture(t);let at=time;const input={...day(),date:'2026-11-30'};
  if(mutation==='gap')input.bars.splice(PHASES[phase].count-1,1);
  if(mutation==='duplicate')input.bars[1].time='09:35';
  const handler=createPredictionHandlers({now:()=>Date.parse(`2026-11-30T${at}+08:00`),snapshot:async()=>{
   if(mutation==='crossing')at=PHASES[phase].end+':00';
   return Response.json({source:mutation==='source'?'other':'腾讯行情',indices:[{symbol:'sh000001',name:'上证指数'},{symbol:'sh000852',name:'中证1000'}].map(index=>({...index,quoteAt:`2026-11-30T${mutation==='future'?'15:00:00':time}+08:00`,days:[input]}))});
  }});
  const response=await handler.onRequestPost(post(DB,phase));assert.equal(response.status,mutation==='crossing'?200:503,`${phase}/${mutation}`);assert.equal(sql.prepare("SELECT count(*) n FROM a_index_opening_predictions_v2 WHERE status='frozen'").get().n,0);
 }
});
test('v2 exact readback, calendar coverage, version validation and pre-effective gate remain fail closed',async t=>{
 for(const mode of ['loss','corrupt','calendar']) {
  const {sql,DB}=await fixture(t);const batch=DB.batch.bind(DB);
  if(mode==='calendar')sql.exec('DELETE FROM market_calendar');
  else DB.batch=async rows=>{const out=await batch(rows);if(mode==='loss')return [];sql.exec('DROP TRIGGER a_index_opening_predictions_v2_no_update');const row=sql.prepare('SELECT rowid,record_json FROM a_index_opening_predictions_v2 LIMIT 1').get();const r=JSON.parse(row.record_json);r.reason='corrupt';sql.prepare('UPDATE a_index_opening_predictions_v2 SET record_json=? WHERE rowid=?').run(JSON.stringify(r),row.rowid);return out;};
  const h=createPredictionHandlers({now:()=>Date.parse('2026-11-30T11:05:00+08:00')});const res=await h.onRequestPost(post(DB,'final'));assert.equal(res.status,503);
 }
 const {sql,DB}=await fixture(t);const h=createPredictionHandlers({now:()=>Date.parse('2026-11-27T11:05:00+08:00')});const res=await h.onRequestPost(post(DB,'final'));assert.equal(res.status,200);assert.equal((await res.json()).skipped,'before_effective_date');assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_predictions_v2').get().n,0);
 for(const q of ['?version=bad','?version=opening-momentum-v1&version=opening-momentum-v2','?date=2026-02-30','?foo=x'])assert.equal((await h.onRequestGet({env:{DB},request:new Request(route+q)})).status,400);
});

test('v2 activation calendar includes elapsed first day even when first stored row is later',async t=>{
 const {sql,DB}=await fixture(t);sql.prepare("INSERT INTO market_calendar(market,trade_date,is_open,source) VALUES ('CN_A','2026-12-01',1,'test')").run();
 const r={date:'2026-12-01',symbol:'sh000001',name:'上证指数',phase:'initial',cutoff:'09:45',frozen_at:null,status:'missing',prediction:null,reason:'未在冻结窗口内生成预测（上线前/行情故障）',previous_close:null,cutoff_price:null,evidence_hash:null,evidence:null,actual:null,hit:null};sql.prepare('INSERT INTO a_index_opening_predictions_v2 VALUES (?,?,?,?,?)').run(r.date,r.symbol,r.phase,r.status,JSON.stringify(r));
 const h=createPredictionHandlers({now:()=>Date.parse('2026-12-01T11:05:00+08:00')});const response=await h.onRequestPost(post(DB,'final'));assert.equal(response.status,200);assert.equal((await response.json()).summary.reduce((n,r)=>n+r.expected,0),12);
});

test('v2 260 complete days reach every active prediction source within 50 D1 calls',async t=>{
 const {sql,DB}=await fixture(t);sql.exec('DELETE FROM market_calendar');
 const dates=[];for(let ms=Date.parse('2026-11-30');dates.length<261;ms+=86400000)if(new Date(ms).getUTCDay()%6!==0)dates.push(new Date(ms).toISOString().slice(0,10));
 const {createHash}=await import('node:crypto');const indices=[{symbol:'sh000001',name:'上证指数'},{symbol:'sh000852',name:'中证1000'}];
 for(const date of dates)sql.prepare("INSERT INTO market_calendar(market,trade_date,is_open,source) VALUES ('CN_A',?,1,'test')").run(date);
 for(const date of dates.slice(0,-1))for(const index of indices)for(const phase of Object.keys(PHASES)) {
  const prediction=predictOpening(day(),phase),stamp=`${date}T${PHASES[phase].start}:00+08:00`,evidence={...prediction.evidence,quoteAt:stamp,source:'腾讯行情'};
  const r={date,...index,phase,...prediction,evidence,evidence_hash:createHash('sha256').update(JSON.stringify(evidence)).digest('hex'),frozen_at:stamp,status:'frozen',reason:null,actual:null,hit:null};sql.prepare('INSERT INTO a_index_opening_predictions_v2 VALUES (?,?,?,?,?)').run(date,index.symbol,phase,r.status,JSON.stringify(r));
 }
 const current=dates.at(-1);let time='09:47:00',calls=0,inBatch=false,source=0;const count=()=>{if(!inBatch&&++calls>50)throw Error('budget');};
 const wrapped={prepare(q){const st=DB.prepare(q),wrap=x=>Object.fromEntries(['all','first','run'].map(k=>[k,async()=>{count();return x[k]();}]));return {...wrap(st),bind:(...a)=>wrap(st.bind(...a))};},async batch(rows){count();inBatch=true;try{return await DB.batch(rows);}finally{inBatch=false;}}};
 const h=createPredictionHandlers({now:()=>Date.parse(`${current}T${time}+08:00`),snapshot:async()=>{source++;return Response.json({source:'腾讯行情',indices:indices.map(index=>({...index,quoteAt:`${current}T${time}+08:00`,days:[{...day(),date:current}]}))});}});
 for(const [phase,stamp] of [['initial','09:47:00'],['confirm','10:02:00'],['final','11:02:00'],['settle','15:09:00']]) {
  calls=0;time=stamp;const response=await h.onRequestPost(post(wrapped,phase));assert.equal(response.status,200);assert.ok(calls<=50);t.diagnostic(`v2 260 complete days ${phase}: ${calls} calls`);
 }
 assert.equal(source,4);assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_predictions_v2').get().n,261*6);
});
test('deployed v2 final route uses real snapshot adapter with mocked 48-slot feed and 18-bar cutoff evidence',async t=>{
 const {sql,DB}=await fixture(t);t.mock.method(Date,'now',()=>Date.parse('2026-11-30T11:02:00+08:00'));
 const calls=[];t.mock.method(globalThis,'fetch',async url=>{
  calls.push(String(url));const symbol=new URL(url).searchParams.get('param').split(',')[0],name=symbol==='sh000001'?'上证指数':'中证1000';const fields=Array(31).fill('');[fields[0],fields[1],fields[2],fields[3],fields[4],fields[30]]=['1',name,symbol.slice(2),'100.3','100','20261130110200'];
  const root={qt:{[symbol]:fields}};if(String(url).includes('/mkline?'))root.m5=times.map(time=>['20261130'+time.replace(':',''),'100','100.3','101','99']);else root.day=[['2026-11-27','100','100','101','99']];return Response.json({code:0,data:{[symbol]:root}});
 });
 const descriptor=Object.getOwnPropertyDescriptor(globalThis,'caches');Object.defineProperty(globalThis,'caches',{configurable:true,value:{default:{match:async()=>undefined}}});t.after(()=>{if(descriptor)Object.defineProperty(globalThis,'caches',descriptor);else delete globalThis.caches;});
 const {onRequestPost}=await import('../functions/api/public/v1/a-index-opening-predictions.js');const response=await onRequestPost(post(DB,'final'));assert.equal(response.status,200);const body=await response.json();assert.equal(body.records.length,6);assert.ok(body.records.filter(r=>r.phase==='final').every(r=>r.evidence.bars.length===18&&r.evidence.period_bars.length===3));assert.equal(calls.length,4);
});

test('v2 rejects client clocks, unauthorized writes, oversized bodies and missing schema before source access',async t=>{
 const {DB}=await fixture(t);let source=0;const h=createPredictionHandlers({now:()=>Date.parse('2026-11-30T09:47:00+08:00'),snapshot:()=>{source++;throw Error('unexpected');}});
 const ctx=post(DB,'initial');ctx.request=new Request(route,{method:'POST',headers:{authorization:'Bearer wrong'},body:'{}'});assert.equal((await h.onRequestPost(ctx)).status,401);
 for(const body of [{phase:'initial',clock:'09:47'},{phase:'final',records:[]},{phase:'initial',date:'2026-11-30'},{phase:'bad'},null,[]]) {
  const c=post(DB,'initial');c.request=new Request(route,{method:'POST',headers:{authorization:'Bearer secret'},body:JSON.stringify(body)});assert.equal((await h.onRequestPost(c)).status,400);
 }
 const large=post(DB,'initial');large.request=new Request(route,{method:'POST',headers:{authorization:'Bearer secret'},body:' '.repeat(2048)+'{}'});assert.equal((await h.onRequestPost(large)).status,413);
 assert.equal((await h.onRequestGet({request:new Request(route),env:{}})).status,503);assert.equal(source,0);
});
test('v2 settlement original anchor drift and deadline races retain prediction evidence and withhold outcomes',async t=>{
 for(const mode of ['drift','crossing']) {
  const {sql,DB}=await fixture(t);let time='09:47:00';const indices=[{symbol:'sh000001',name:'上证指数'},{symbol:'sh000852',name:'中证1000'}];
  const h=createPredictionHandlers({now:()=>Date.parse(`2026-11-30T${time}+08:00`),snapshot:async()=>{
   const quote=time;const input={...day(),date:'2026-11-30'};
   if(time==='15:14:59') {if(mode==='drift')input.previousClose=101;else time='15:15:00';}
   return Response.json({source:'腾讯行情',indices:indices.map(index=>({...index,quoteAt:`2026-11-30T${quote}+08:00`,days:[input]}))});
  }});
  assert.equal((await h.onRequestPost(post(DB,'initial'))).status,200);const initial=sql.prepare("SELECT record_json FROM a_index_opening_predictions_v2 WHERE phase='initial' ORDER BY symbol").all();time='15:14:59';const res=await h.onRequestPost(post(DB,'settle'));assert.equal(res.status,mode==='drift'?503:200);assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_settlements_v2').get().n,0);assert.deepEqual(sql.prepare("SELECT record_json FROM a_index_opening_predictions_v2 WHERE phase='initial' ORDER BY symbol").all(),initial);
 }
});

test('v2 GET latest=1 returns the newest ledger date with the full dates list and lifetime summary', async t => {
 const {DB}=await fixture(t);
 const handler=createPredictionHandlers({now:()=>Date.parse('2026-11-30T11:05:00+08:00'),snapshot:()=>{throw Error('late source');}});
 const posted=await handler.onRequestPost(post(DB,'final'));assert.equal(posted.status,200);
 const full=await (await handler.onRequestGet({env:{DB},request:new Request(route)})).json();
 const response=await handler.onRequestGet({env:{DB},request:new Request(route+'?latest=1')});
 assert.equal(response.status,200);const body=await response.json();
 assert.equal(body.records.length,6);assert.deepEqual(body.records,full.records.filter(row=>row.date===full.dates[0]));
 assert.deepEqual(body.dates,full.dates);assert.deepEqual(body.summary,full.summary);
 for(const query of ['?latest=2','?latest=1&date=2026-11-30','?latest=1&version=opening-momentum-v2','?latest=1&latest=1']) {
  assert.equal((await handler.onRequestGet({env:{DB},request:new Request(route+query)})).status,400,query);
 }
});
