import test from 'node:test';
import assert from 'node:assert/strict';

import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
const api = await import('../functions/api/public/v1/a-index-opening-predictions.js').catch(() => ({}));
const route = 'https://example.test/api/public/v1/a-index-opening-predictions';
const request = (body, token='secret') => new Request(route,{method:'POST',headers:{authorization:`Bearer ${token}`,'content-type':'application/json'},body:JSON.stringify(body)});

async function database() {
  const sql = new DatabaseSync(':memory:');
  sql.exec(await readFile(new URL('../migrations/0002_market_calendar.sql',import.meta.url),'utf8'));
  const migration = await readFile(new URL('../migrations/0023_a_index_opening_predictions.sql',import.meta.url),'utf8').catch(()=>null);
  assert.ok(migration,'explicit prediction migration exists'); sql.exec(migration);
  const statements = [];
  const run = (stmt,args=[]) => ({success:true,meta:{changes:stmt.run(...args).changes}});
  const DB = {prepare(query) {
    statements.push(query);
    const stmt = sql.prepare(query);
    return {bind(...args) {return {all:async()=>({results:stmt.all(...args)}),first:async()=>stmt.get(...args)||null,run:async()=>run(stmt,args)};},
      all:async()=>({results:stmt.all()}),first:async()=>stmt.get()||null,run:async()=>run(stmt)};
  },async batch(batch) {sql.exec('BEGIN');try{const out=[];for(const statement of batch)out.push(await statement.run());sql.exec('COMMIT');return out;}catch(e){sql.exec('ROLLBACK');throw e;}}};
  return {sql,DB,statements};
}
const savedRecord = (date,phase='initial',symbol='sh000001') => {
  const prediction=rules.predictOpening(day(),phase), time=phase==='initial'?'09:46:00':'10:31:00';
  const evidence={...prediction.evidence,quoteAt:`${date}T${time}+08:00`,source:'腾讯行情'};
  return {date,symbol,name:symbol==='sh000001'?'上证指数':'中证1000',phase,...prediction,frozen_at:`${date}T${time}+08:00`,status:'frozen',reason:null,evidence_hash:createHash('sha256').update(JSON.stringify(evidence)).digest('hex'),evidence,actual:null,hit:null};
};
const seed = (sql,record) => sql.prepare('INSERT INTO a_index_opening_predictions(trade_date,symbol,phase,status,record_json) VALUES (?,?,?,?,?)').run(record.date,record.symbol,record.phase,record.status,JSON.stringify(record));

function snapshot(time='09:46:00',price=100.3) {
  return {source:'腾讯行情',indices:[{symbol:'sh000001',name:'上证指数'},{symbol:'sh000852',name:'中证1000'}].map(index=>({...index,quoteAt:`2026-11-30T${time}+08:00`,days:[day(price)]}))};
}
function openDay(sql,date='2026-11-30',isOpen=1) {
  sql.prepare("INSERT INTO market_calendar(market,trade_date,is_open,source) VALUES ('CN_A',?,?, 'test')").run(date,isOpen);
}
const context = DB => ({request:request({phase:'initial'}),env:{DB,LOW_CHIP_SYNC_TOKEN:'secret'}});

test('POST freezes validated cutoff evidence once and reads the durable winner', async () => {
  const {sql,DB} = await database(); openDay(sql);
  let feed = snapshot(); const calls = [];
  const handler = api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T09:46:00+08:00'),snapshot:async ctx=>{calls.push(ctx);return Response.json(feed);}});
  let response = await handler.onRequestPost(context(DB));
  assert.equal(response.status,200); const first = await response.json();
  assert.equal(first.records.length,2); assert.equal(first.records[0].status,'frozen');
  assert.equal(first.records[0].prediction,'up'); assert.equal(first.records[0].evidence.bars.length,3);
  assert.match(first.records[0].evidence_hash,/^[a-f0-9]{64}$/);
  assert.equal(first.records[0].evidence.source,'腾讯行情');
  assert.equal(calls[0].request.url,'https://example.test/api/public/v1/a-index-opening');
  assert.equal(calls[0].request.headers.has('authorization'),false);
  assert.equal(calls[0].waitUntil,undefined);
  feed = snapshot('09:46:00',99.7);
  response = await handler.onRequestPost(context(DB));
  assert.deepEqual((await response.json()).records,first.records);
  assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_predictions').get().n,2);
  assert.throws(()=>sql.exec("UPDATE a_index_opening_predictions SET status='missing'"),/immutable/);
  sql.close();
});

test('closed or unknown calendar and every freeze window boundary gate source access', async () => {
  for(const [time,open,status,expected] of [['09:45:59',1,200,0],['09:46:00',1,200,2],['09:48:59',1,200,2],['09:49:00',1,200,2],['09:46:00',0,200,0],['09:46:00',null,503,0]]) {
    const {sql,DB} = await database(); if(open!==null)openDay(sql,'2026-11-30',open);
    let calls = 0;
    const handler = api.createPredictionHandlers({now:()=>Date.parse(`2026-11-30T${time}+08:00`),snapshot:async()=>{calls++;return Response.json(snapshot(time));}});
    const response = await handler.onRequestPost(context(DB)); assert.equal(response.status,status,time);
    const rows = sql.prepare('SELECT * FROM a_index_opening_predictions').all(); assert.equal(rows.length,expected,time);
    assert.equal(calls, time>='09:46:00'&&time<'09:49:00'&&open===1?1:0);
    if(time==='09:49:00') {const body=await response.json();assert.ok(body.records.every(row=>row.status==='missing'&&row.prediction===null));assert.equal(body.summary[0].settled,0);}
    sql.close();
  }
});

test('late confirm tick fills historical missing slots without altering frozen predictions', async () => {
  const {sql,DB} = await database(); openDay(sql,'2026-11-27'); openDay(sql);
  seed(sql,savedRecord('2026-11-27'));
  const handler = api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T10:31:00+08:00'),snapshot:async()=>Response.json(snapshot('10:31:00'))});
  const response = await handler.onRequestPost({...context(DB),request:request({phase:'confirm'})});
  assert.equal(response.status,200);const body=await response.json();
  assert.equal(body.records.length,4); assert.equal(body.records.filter(row=>row.status==='missing').length,2);
  assert.equal(body.records.filter(row=>row.status==='frozen').length,2);
  assert.equal(body.summary[0].expected,2); assert.equal(body.summary[0].frozen,1);
  assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_predictions').get().n,8);
  const old=JSON.parse(sql.prepare("SELECT record_json FROM a_index_opening_predictions WHERE trade_date='2026-11-27' AND symbol='sh000001' AND phase='initial'").get().record_json);
  assert.deepEqual(old,savedRecord('2026-11-27'));
  sql.close();
});

test('settle adds immutable close outcomes using original anchors while leaving prediction evidence exact', async () => {
  const {sql,DB} = await database(); openDay(sql);
  seed(sql,savedRecord('2026-11-30')); seed(sql,savedRecord('2026-11-30','confirm'));
  let feed = snapshot('15:00:00'); feed.indices.forEach(row=>row.days[0].close=101);
  const handler = api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T15:08:00+08:00'),snapshot:async()=>Response.json(feed)});
  const ctx = ()=>({...context(DB),request:request({phase:'settle'})});
  let response = await handler.onRequestPost(ctx()); assert.equal(response.status,200);
  const body=await response.json(); const settled=body.records.filter(row=>row.status==='frozen');
  assert.equal(settled.length,2); assert.ok(settled.every(row=>row.actual.close===101&&row.actual.change_pct===1&&row.hit===true));
  assert.equal(body.records.filter(row=>row.status==='missing').length,2);
  assert.ok(body.records.filter(row=>row.status==='missing').every(row=>row.hit===null));
  feed.indices.forEach(row=>row.days[0].close=99);
  response = await handler.onRequestPost(ctx()); assert.equal(response.status,200);
  assert.deepEqual((await response.json()).records,body.records);
  const raw=JSON.parse(sql.prepare("SELECT record_json FROM a_index_opening_predictions WHERE symbol='sh000001' AND phase='initial'").get().record_json);
  assert.deepEqual(raw,savedRecord('2026-11-30'));
  assert.throws(()=>sql.exec("UPDATE a_index_opening_settlements SET actual_json='{}'"),/immutable/);
  sql.close();
});

test('missing predictions still archive verified actual close without entering accuracy denominator', async()=>{
  const {sql,DB}=await database();openDay(sql);
  const feed=snapshot('15:00:00');feed.indices.forEach(row=>row.days[0].close=99.7);
  const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T15:09:00+08:00'),snapshot:async()=>Response.json(feed)});
  const response=await handler.onRequestPost({...context(DB),request:request({phase:'settle'})});
  assert.equal(response.status,200);const body=await response.json();assert.equal(body.records.length,4);
  assert.ok(body.records.every(row=>row.status==='missing'&&row.actual?.close===99.7&&row.actual.direction==='down'&&row.hit===null));
  assert.ok(body.summary.every(row=>row.settled===0&&row.accuracy===null));sql.close();
});

test('settlement anchor drift reports UNAVAILABLE with zero outcome writes', async () => {
  const {sql,DB} = await database();openDay(sql);seed(sql,savedRecord('2026-11-30'));
  const feed=snapshot('15:00:00');feed.indices[0].days[0].previousClose=101;
  const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T15:08:00+08:00'),snapshot:async()=>Response.json(feed)});
  const response=await handler.onRequestPost({...context(DB),request:request({phase:'settle'})});
  assert.equal(response.status,503);const body=await response.json();assert.equal(body.status,'UNAVAILABLE');assert.match(body.reason,/anchor changed/i);
  assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_settlements').get().n,0);sql.close();
});

test('immutable frozen replay succeeds with source offline and request queries are rejected', async () => {
  const {sql,DB}=await database();openDay(sql);
  for(const index of rules.INDICES)seed(sql,savedRecord('2026-11-30','initial',index.symbol));
  let calls=0;const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T09:47:00+08:00'),snapshot:async()=>{calls++;throw new Error('offline');}});
  let response=await handler.onRequestPost(context(DB));assert.equal(response.status,200);assert.equal(calls,0);
  const req=request({phase:'initial'});
  response=await handler.onRequestPost({...context(DB),request:new Request(route+'?date=2026-11-30',req)});
  assert.equal(response.status,400);sql.close();
});

test('confirmed invalid sources and future quotes fail closed with no frozen rows', async () => {
  for(const mutate of [
    p=>p.source='other',p=>p.indices.push(structuredClone(p.indices[0])),p=>p.indices[1].symbol='sh000001',p=>p.indices[0].name='fake',
    p=>p.indices[0].days.push(structuredClone(p.indices[0].days[0])),p=>p.indices[0].quoteAt='2026-11-30T10:31:01+08:00',
    p=>p.indices[0].quoteAt='2026-11-30T10:29:59+08:00',p=>p.indices[0].quoteAt='2026-11-27T10:31:00+08:00',
    p=>p.indices[0].days[0].bars.splice(8,1),p=>p.indices[0].days[0].bars[5].time='09:55',p=>p.indices[0].days[0].bars[9].low=200,
  ]) {
    const {sql,DB}=await database();openDay(sql);const feed=snapshot('10:31:00');mutate(feed);
    const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T10:31:00+08:00'),snapshot:async()=>Response.json(feed)});
    const response=await handler.onRequestPost({...context(DB),request:request({phase:'confirm'})});
    assert.equal(response.status,503,mutate.toString());
    assert.equal(sql.prepare("SELECT count(*) n FROM a_index_opening_predictions WHERE status='frozen'").get().n,0);sql.close();
  }
});

test('fetch crossing freeze or settlement deadline cannot write predictions or outcomes', async () => {
  for(const [phase,before,after] of [['initial','09:48:59','09:49:00'],['confirm','10:33:59','10:34:00'],['settle','15:14:59','15:15:00']]) {
    const {sql,DB}=await database();openDay(sql);if(phase==='settle')seed(sql,savedRecord('2026-11-30'));
    let time=before;
    const handler=api.createPredictionHandlers({now:()=>Date.parse(`2026-11-30T${time}+08:00`),snapshot:async()=>{time=after;return Response.json(snapshot(before));}});
    const response=await handler.onRequestPost({...context(DB),request:request({phase})});
    assert.equal(response.status,200);assert.equal((await response.json()).skipped,'outside_window');
    assert.equal(sql.prepare("SELECT count(*) n FROM a_index_opening_predictions WHERE status='frozen'").get().n,phase==='settle'?1:0);
    assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_settlements').get().n,0);sql.close();
  }
});

test('silent storage loss is detected for elapsed missing records', async () => {
  const {sql,DB}=await database();openDay(sql);DB.batch=async()=>[];
  const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T09:49:00+08:00'),snapshot:async()=>{throw new Error('unexpected source');}});
  const response=await handler.onRequestPost(context(DB));assert.equal(response.status,503);
  assert.match((await response.json()).reason,/readback/i);sql.close();
});

test('deployed default handler calls real quote adapter with transport and clock mocked', async t => {
  const {sql,DB}=await database();openDay(sql);
  t.mock.method(Date,'now',()=>Date.parse('2026-11-30T09:46:00+08:00'));
  const calls=[];
  t.mock.method(globalThis,'fetch',async url=>{
    calls.push(String(url));const [symbol]=new URL(url).searchParams.get('param').split(',');
    const name=rules.INDICES.find(row=>row.symbol===symbol).name;
    const fields=Array(31).fill('');[fields[0],fields[1],fields[2],fields[3],fields[4],fields[30]]=['1',name,symbol.slice(2),'100.3','100','20261130094600'];
    const root={qt:{[symbol]:fields}};
    if(String(url).includes('/mkline?'))root.m5=times.slice(0,3).map(time=>['20261130'+time.replace(':',''),'100','100.3','101','99']);
    else root.day=[['2026-11-27','100','100','101','99']];
    return Response.json({code:0,data:{[symbol]:root}});
  });
  const previousCaches=Object.getOwnPropertyDescriptor(globalThis,'caches');
  Object.defineProperty(globalThis,'caches',{configurable:true,value:{default:{match:async()=>undefined,put:async()=>{throw new Error('cache persistence disabled');}}}});
  t.after(()=>{if(previousCaches)Object.defineProperty(globalThis,'caches',previousCaches);else delete globalThis.caches;});
  const response=await api.onRequestPost(context(DB));assert.equal(response.status,200);
  assert.equal((await response.json()).records.length,2);assert.equal(calls.length,4);sql.close();
});

test('post-deployment late confirm and post-settle audit write only four honest missing slots', async () => {
  for(const [phase,time] of [['confirm','10:36:00'],['settle','15:15:00']]) {
    const {sql,DB}=await database();openDay(sql);
    const handler=api.createPredictionHandlers({now:()=>Date.parse(`2026-11-30T${time}+08:00`),snapshot:async()=>{throw new Error('late freeze forbidden');}});
    const response=await handler.onRequestPost({...context(DB),request:request({phase})});
    assert.equal(response.status,200);const body=await response.json();assert.equal(body.status,'ok');assert.equal(body.records.length,4);
    assert.ok(body.records.every(row=>row.status==='missing'&&row.prediction===null&&row.actual===null&&row.reason==='未在冻结窗口内生成预测（上线前/行情故障）'));
    assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_settlements').get().n,0);sql.close();
  }
});

test('historical weekday calendar holes stop POST before writes and GET before lifetime claims', async () => {
  const {sql,DB}=await database();openDay(sql,'2026-11-26');openDay(sql);
  seed(sql,savedRecord('2026-11-26'));
  const original=sql.prepare('SELECT * FROM a_index_opening_predictions').all();
  const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T10:36:00+08:00'),snapshot:async()=>{throw new Error('unexpected fetch');}});
  for(const response of [await handler.onRequestPost({...context(DB),request:request({phase:'confirm'})}),await handler.onRequestGet({request:new Request(route),env:{DB}})]) {
    assert.equal(response.status,503);assert.match((await response.json()).reason,/calendar unknown/i);
  }
  assert.deepEqual(sql.prepare('SELECT * FROM a_index_opening_predictions').all(),original);
  openDay(sql,'2026-11-27');
  const incomplete=await handler.onRequestGet({request:new Request(route),env:{DB}});
  assert.equal(incomplete.status,503);assert.match((await incomplete.json()).reason,/coverage unknown/i);
  const response=await handler.onRequestPost({...context(DB),request:request({phase:'confirm'})});
  assert.equal(response.status,200);const body=await response.json();
  assert.equal(body.summary.reduce((total,row)=>total+row.expected,0),12);
  assert.equal((await handler.onRequestGet({request:new Request(route),env:{DB}})).status,200);
  sql.close();
});

test('calendar explicitly open weekend contributes four elapsed slots', async () => {
  const {sql,DB}=await database();openDay(sql,'2026-11-27');openDay(sql,'2026-11-28');openDay(sql);
  seed(sql,savedRecord('2026-11-27'));
  const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T10:36:00+08:00')});
  const response=await handler.onRequestPost({...context(DB),request:request({phase:'confirm'})});
  assert.equal(response.status,200);assert.equal((await response.json()).summary.reduce((n,row)=>n+row.expected,0),12);sql.close();
});

test('newly written prediction, missing and settlement JSON must read back exactly', async () => {
  for(const [phase,time,table,field,mutate] of [
    ['initial','09:46:00','predictions','record_json',r=>r.prediction='down'],
    ['initial','09:46:00','predictions','record_json',r=>r.evidence_hash='corrupt'],
    ['initial','09:46:00','predictions','record_json',r=>r.frozen_at='2026-11-30T01:46:01.000Z'],
    ['confirm','10:36:00','predictions','record_json',r=>r.reason='wrong'],
    ['confirm','10:36:00','predictions','record_json',r=>r.prediction='flat'],
    ['settle','15:08:00','settlements','actual_json',r=>r.close=102],
    ['settle','15:08:00','settlements','actual_json',r=>r.direction='up'],
    ['settle','15:08:00','settlements','actual_json',r=>r.settled_at='2026-11-30T07:08:01.000Z'],
  ]) {
    const {sql,DB}=await database();openDay(sql);
    // Corrupt only after a real SQLite INSERT and valid changes metadata.
    const batch=DB.batch.bind(DB);DB.batch=async statements=>{
      const result=await batch(statements);
      if(table==='settlements'&&!sql.prepare('SELECT 1 FROM a_index_opening_settlements').get())return result;
      sql.exec(`DROP TRIGGER IF EXISTS a_index_opening_${table}_no_update`);
      const row=sql.prepare(`SELECT rowid,${field} value FROM a_index_opening_${table} LIMIT 1`).get();
      const value=JSON.parse(row.value);mutate(value);sql.prepare(`UPDATE a_index_opening_${table} SET ${field}=? WHERE rowid=?`).run(JSON.stringify(value),row.rowid);
      return result;
    };
    const handler=api.createPredictionHandlers({now:()=>Date.parse(`2026-11-30T${time}+08:00`),snapshot:async()=>Response.json(snapshot(time))});
    const response=await handler.onRequestPost({...context(DB),request:request({phase})});
    assert.equal(response.status,503,`${phase} ${mutate}`);assert.match((await response.json()).reason,/readback/i);sql.close();
  }
});

test('concurrent first-writer winner permits another frozen timestamp and rejects corrupt evidence', async () => {
  for(const mutate of [r=>{},r=>r.prediction='down',r=>r.evidence_hash='corrupt',r=>r.cutoff_price=99]) {
    const {sql,DB}=await database();openDay(sql);const batch=DB.batch.bind(DB);
    DB.batch=async statements=>{
      for(const index of rules.INDICES) {const record=savedRecord('2026-11-30','initial',index.symbol);record.frozen_at='2026-11-30T09:46:30+08:00';mutate(record);seed(sql,record);}
      DB.batch=batch;return batch(statements);
    };
    const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T09:47:00+08:00'),snapshot:async()=>Response.json(snapshot('09:47:00'))});
    const response=await handler.onRequestPost(context(DB));assert.equal(response.status,mutate.toString().includes('=>{}')?200:503,mutate.toString());sql.close();
  }
});

test('failed or absent D1 changes metadata cannot acknowledge prediction writes', async () => {
  for(const change of [out=>out.map(()=>({success:false,meta:{changes:1}})),out=>out.map(()=>({success:true})),out=>out.map(()=>({success:true,meta:{changes:2}}))]) {
    const {sql,DB}=await database();openDay(sql);const batch=DB.batch.bind(DB);DB.batch=async rows=>change(await batch(rows));
    const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T09:46:00+08:00'),snapshot:async()=>Response.json(snapshot())});
    const response=await handler.onRequestPost(context(DB));assert.equal(response.status,503);sql.close();
  }
});

test('authenticated oversized request body is bounded before database access', async () => {
  const handler=api.createPredictionHandlers();const ctx=context({prepare(){throw new Error('DB touched');}});
  ctx.request=new Request(route,{method:'POST',headers:{authorization:'Bearer secret'},body:' '.repeat(2048)+'{"phase":"initial"}'});
  const response=await handler.onRequestPost(ctx);assert.equal(response.status,413);
});

test('existing immutable settlement winners validate derived values while accepting their original timestamp', async () => {
  for(const corrupt of [false,true]) {
    const {sql,DB}=await database();openDay(sql);let raced=false;const batch=DB.batch.bind(DB);
    const prepare=DB.prepare.bind(DB);
    DB.prepare=query=>{
      const statement=prepare(query);
      if(query.includes('INSERT INTO a_index_opening_settlements')) {
        const bind=statement.bind.bind(statement);
        statement.bind=(...args)=>{
          if(!raced) {
            const actual=JSON.parse(args[3]);actual.settled_at='2026-11-30T15:08:30+08:00';if(corrupt)actual.change_pct=777;
            sql.prepare('INSERT INTO a_index_opening_settlements(trade_date,symbol,phase,actual_json) VALUES(?,?,?,?)').run(args[0],args[1],args[2],JSON.stringify(actual));raced=true;
          }
          return bind(...args);
        };
      }
      return statement;
    };
    const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T15:09:00+08:00'),snapshot:async()=>Response.json(snapshot('15:09:00'))});
    const response=await handler.onRequestPost({...context(DB),request:request({phase:'settle'})});assert.equal(response.status,corrupt?503:200);sql.close();
  }
});

function budgetedDB(DB,limit) {
  let calls=0,inBatch=false;const batches=[];
  const count=()=>{if(!inBatch && ++calls>limit)throw new Error('D1 query limit exceeded');};
  return {get calls(){return calls;},batches,DB:{prepare(query){
    const wrap=statement=>Object.fromEntries(['all','first','run'].map(method=>[method,async()=>{count();return statement[method]();}]));
    const stmt=DB.prepare(query);return {...wrap(stmt),bind:(...args)=>wrap(stmt.bind(...args))};
  },async batch(statements){count();batches.push(statements.length);inBatch=true;try{return await DB.batch(statements);}finally{inBatch=false;}}}};
}
async function historyFixture(complete=true) {
  const fixture=await database(),dates=[];
  for(let ms=Date.parse('2026-11-27');dates.length<260;ms-=86400000)if(new Date(ms).getUTCDay()%6!==0)dates.unshift(new Date(ms).toISOString().slice(0,10));
  for(const date of dates){openDay(fixture.sql,date);if(complete)for(const index of rules.INDICES)for(const phase of ['initial','confirm'])seed(fixture.sql,savedRecord(date,phase,index.symbol));}
  if(!complete)seed(fixture.sql,savedRecord(dates[0]));
  openDay(fixture.sql);return fixture;
}

test('260 complete trading days reach initial and confirm sources below Free query budget', async t => {
  for(const limit of [1000,50])for(const [phase,time] of [['initial','09:46:00'],['confirm','10:31:00']]) {
    const {sql,DB}=await historyFixture();const budget=budgetedDB(DB,limit);let source=0;
    const handler=api.createPredictionHandlers({now:()=>Date.parse(`2026-11-30T${time}+08:00`),snapshot:async()=>{source++;return Response.json(snapshot(time));}});
    const response=await handler.onRequestPost({...context(budget.DB),request:request({phase})});
    assert.equal(response.status,200,`${phase} limit=${limit} calls=${budget.calls}`);assert.equal(source,1);
    assert.ok(budget.calls<15,`calls=${budget.calls}`);assert.ok(budget.batches.every(n=>n<=80));
    assert.equal(budget.batches.reduce((n,size)=>n+size,0),phase==='initial'?2:4,'only today’s absent records are submitted');
    assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_predictions').get().n,phase==='initial'?1042:1044);
    t.diagnostic(`${phase}, limit ${limit}: ${budget.calls} calls`);sql.close();
  }
});

test('260-day missing backlog writes only missing rows in bounded verified chunks under 50 calls', async t => {
  const {sql,DB}=await historyFixture(false);const budget=budgetedDB(DB,50);
  const handler=api.createPredictionHandlers({now:()=>Date.parse('2026-11-30T10:36:00+08:00')});
  const response=await handler.onRequestPost({...context(budget.DB),request:request({phase:'confirm'})});
  assert.equal(response.status,200,`calls=${budget.calls}`);assert.ok(budget.calls<=50);assert.ok(budget.batches.every(n=>n<=80));
  assert.equal(sql.prepare('SELECT count(*) n FROM a_index_opening_predictions').get().n,1044);
  assert.equal(budget.batches.reduce((n,size)=>n+size,0),1043);t.diagnostic(`backlog: ${budget.calls} calls`);sql.close();
});

test('GET returns last 60 dates with lifetime summary and performs only SELECT', async () => {
  const {sql,DB,statements} = await database();
  for(let i=0;i<65;i++) {
    const date = new Date(Date.UTC(2026,7,1+i)).toISOString().slice(0,10);
    for(const index of rules.INDICES)for(const phase of ['initial','confirm'])seed(sql,savedRecord(date,phase,index.symbol));openDay(sql,date);
    sql.prepare('INSERT INTO a_index_opening_settlements(trade_date,symbol,phase,actual_json) VALUES (?,?,?,?)').run(date,'sh000001','initial',JSON.stringify({close:101,previous_close:100,change_pct:1,direction:'up',settled_at:date+'T15:08:00+08:00'}));
  }
  const handler = api.createPredictionHandlers({now:()=>Date.UTC(2026,7,65,8)});
  let response = await handler.onRequestGet({request:new Request(route),env:{DB}});
  assert.equal(response.status,200); let body = await response.json();
  assert.equal(body.records.length,240); assert.equal(body.dates.length,60); assert.ok(body.dates[0]>body.dates[1]);
  assert.equal(body.summary[0].expected,65); assert.equal(body.summary[0].hits,65); assert.equal(body.summary[0].accuracy,100);
  assert.equal(body.records.find(row=>row.phase==='initial'&&row.symbol==='sh000001').hit,true); assert.equal(body.rule.version,'opening-momentum-v1');
  response = await handler.onRequestGet({request:new Request(route+'?date=2026-08-01'),env:{DB}});
  body = await response.json(); assert.equal(body.records.length,4); assert.equal(body.summary[0].expected,65);
  assert.ok(statements.every(query=>query.trimStart().startsWith('SELECT')));
  sql.close();
});

test('API authenticates before calendar and rejects client-owned clocks or records', async () => {
  assert.equal(typeof api.createPredictionHandlers,'function');
  const handler = api.createPredictionHandlers();
  const DB = {prepare(){throw new Error('DB touched before validation');}};
  let response = await handler.onRequestPost({request:request({phase:'initial'},'bad'),env:{DB,LOW_CHIP_SYNC_TOKEN:'secret'}});
  assert.equal(response.status,401);
  response = await handler.onRequestPost({request:request({phase:'initial'}),env:{DB}});
  assert.equal(response.status,503);
  for (const body of [{phase:'initial',date:'2026-11-30'},{phase:'initial',clock:'09:46'},{phase:'initial',records:[]},{phase:'bad'},null,[]]) {
    response = await handler.onRequestPost({request:request(body),env:{DB,LOW_CHIP_SYNC_TOKEN:'secret'}});
    assert.equal(response.status,400);
  }
  response = await handler.onRequestGet({request:new Request(route),env:{}});
  assert.equal(response.status,503); assert.equal((await response.json()).status,'UNAVAILABLE');
  assert.equal(response.headers.get('cache-control'),'no-store');
  for(const query of ['?date=2026-02-30','?date=2026-11-30&date=2026-11-30','?foo=1','?date=20261130']) {
    assert.equal((await handler.onRequestGet({request:new Request(route+query),env:{DB}})).status,400);
  }
});

const rules = await import('../src/lib/a-index-opening-predictions.js').catch(() => ({}));
const times = ['09:35','09:40','09:45','09:50','09:55','10:00','10:05','10:10','10:15','10:20','10:25','10:30'];
const day = (price = 100.3) => ({date:'2026-11-30',previousClose:100,bars:times.map(time => ({time,open:100,high:Math.max(101,price),low:99,close:price})),close:90});

test('prediction consumes only complete cutoff bars and excludes final close', () => {
  assert.equal(typeof rules.predictOpening, 'function');
  const input = day(); input.bars[11].close = 99.7;
  const initial = rules.predictOpening(input,'initial');
  assert.equal(initial.prediction,'up'); assert.equal(initial.cutoff,'09:45');
  assert.equal(initial.evidence.bars.length,3);
  assert.equal(initial.previous_close,100); assert.equal(initial.cutoff_price,100.3);
  assert.equal(JSON.stringify(initial).includes('"close":90'),false);
  assert.equal(rules.predictOpening(input,'confirm').prediction,'down');
  for (const mutate of [d=>d.bars.splice(1,1),d=>d.bars[1].time='09:35',d=>d.bars[1].high=90,d=>d.previousClose=null]) {
    const bad = day(); mutate(bad); assert.throws(()=>rules.predictOpening(bad,'initial'));
  }
  assert.throws(()=>rules.predictOpening(input,'settle'));
});

test('summary separates missing coverage from scored directional accuracy in all four groups', () => {
  assert.equal(typeof rules.summarizeRecords,'function');
  const rows = [
    {symbol:'sh000001',phase:'initial',status:'missing',prediction:null,actual:{},hit:null},
    {symbol:'sh000001',phase:'initial',status:'frozen',prediction:'flat',actual:{direction:'flat'},hit:true},
    {symbol:'sh000001',phase:'initial',status:'frozen',prediction:'up',actual:null,hit:null},
  ];
  const summary = rules.summarizeRecords(rows);
  assert.equal(summary.length,4);
  assert.deepEqual(summary[0],{symbol:'sh000001',name:'上证指数',phase:'initial',expected:3,frozen:2,missing:1,settled:1,hits:1,accuracy:100,coverage:2/3*100});
  assert.equal(summary[1].accuracy,null); assert.equal(summary[1].coverage,null);
});

test('public metrics use percentage points consumed by UI and cron', () => {
  const summary=rules.summarizeRecords([{symbol:'sh000001',phase:'initial',status:'frozen',hit:true},{symbol:'sh000001',phase:'initial',status:'missing',hit:null}]);
  assert.equal(summary[0].accuracy,100);assert.equal(summary[0].coverage,50);
});

test('decimal threshold includes exact ±0.20% boundaries', () => {
  assert.equal(typeof rules.classifyDirection, 'function');
  for (const [close, previous, expected] of [[100.2,100,'flat'],[99.8,100,'flat'],[100.2001,100,'up'],[99.7999,100,'down'],[3006,3000,'flat'],[2994,3000,'flat'],[0.1002,0.1,'flat']]) {
    assert.equal(rules.classifyDirection(close,previous), expected);
  }
  for (const value of [null,0,-1,Infinity,'100']) assert.throws(() => rules.classifyDirection(value,100));
});
