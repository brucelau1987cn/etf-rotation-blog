import { createPredictionHandlers as createLegacyHandlers } from '../../../_lib/a-index-opening-predictions-v1.js';
import { onRequestGet as openingSnapshot } from './a-index-opening.js';
import { INDICES, PHASES, RULE, predictOpening, classifyDirection, summarizeRecords } from '../../../../src/lib/a-index-opening-predictions.js';

const json = (body, status=200) => Response.json(body,{status,headers:{'cache-control':'no-store'}});
const unavailable = reason => json({status:'UNAVAILABLE',reason},503);
function validDate(value) {
  return typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value) && Number.isFinite(Date.parse(value)) && new Date(value).toISOString().slice(0,10) === value;
}

const EFFECTIVE_DATE = '2026-11-30';
const MISSING_REASON = '未在冻结窗口内生成预测（上线前/行情故障）';
const same = (a,b) => JSON.stringify(a) === JSON.stringify(b);
function requireReadback(condition) { if (!condition) throw new Error('Ledger readback validation failed'); }
function stampInWindow(stamp,date,start,end) {
  const ms=typeof stamp==='string' ? Date.parse(stamp) : NaN;
  const local=Number.isFinite(ms) ? clock(ms) : null;
  return local?.date===date && local.time>=start && local.time<end;
}
async function validateRecord(record, identity) {
  const config=PHASES[record?.phase], index=INDICES.find(row=>row.symbol===record?.symbol);
  requireReadback(config && index && validDate(record.date) && record.date>=EFFECTIVE_DATE && record.name===index.name && record.cutoff===config.cutoff &&
    (!identity || (identity.trade_date===record.date && identity.symbol===record.symbol && identity.phase===record.phase && identity.status===record.status)) && record.actual===null && record.hit===null);
  if(record.status==='missing') {
    requireReadback(record.reason===MISSING_REASON && ['prediction','frozen_at','previous_close','cutoff_price','evidence_hash','evidence'].every(key=>record[key]===null));
    return;
  }
  requireReadback(record.status==='frozen' && record.reason===null && stampInWindow(record.frozen_at,record.date,config.start,config.end));
  const expected=predictOpening({previousClose:record.previous_close,bars:record.evidence?.bars},record.phase);
  requireReadback(record.prediction===expected.prediction && record.cutoff_price===expected.cutoff_price &&
    same(record.evidence?.period_bars,expected.evidence.period_bars) && same(record.evidence?.bars,expected.evidence.bars) && same(record.evidence?.pattern,expected.evidence.pattern) && record.evidence.source==='腾讯行情');
  const quote=record.evidence.quoteAt;
  requireReadback(typeof quote==='string' && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$/.test(quote) && quote.slice(0,10)===record.date &&
    Date.parse(quote)>=Date.parse(`${record.date}T${config.cutoff}:00+08:00`) && Date.parse(quote)<=Date.parse(record.frozen_at) &&
    record.evidence_hash===await evidenceHash(record.evidence));
}
function validateActual(actual,record) {
  const anchor=actual?.previous_close;
  requireReadback(actual && Number.isFinite(anchor) && anchor>0 && Number.isFinite(actual.close) && actual.close>0 &&
    (record.status==='missing' || anchor===record.previous_close) && actual.direction===classifyDirection(actual.close,anchor) &&
    actual.change_pct===(actual.close-anchor)/anchor*100 && stampInWindow(actual.settled_at,record.date,'15:08','15:15'));
}
async function verifiedWrite(db, items, settlement=false) {
  const table=settlement ? 'a_index_opening_settlements_v2' : 'a_index_opening_predictions_v2';
  const field=settlement ? 'actual_json' : 'record_json';
  for(let offset=0;offset<items.length;offset+=80) {
    const part=items.slice(offset,offset+80);
    const result=await db.batch(part.map(item=>settlement ? db.prepare(`INSERT INTO a_index_opening_settlements_v2 (trade_date,symbol,phase,actual_json)
      VALUES (?,?,?,?) ON CONFLICT(trade_date,symbol,phase) DO NOTHING`).bind(item.record.date,item.record.symbol,item.record.phase,JSON.stringify(item.actual)) : predictionInsert(db,item)));
    requireReadback(Array.isArray(result) && result.length===part.length);
    const dates=[...new Set(part.map(item=>(settlement ? item.record : item).date))];
    const {results:savedRows}=await db.prepare(`SELECT * FROM ${table} WHERE trade_date IN (${dates.map(()=>'?').join(',')})`).bind(...dates).all();
    requireReadback(Array.isArray(savedRows));
    const savedByKey=new Map(savedRows.map(row=>[`${row.trade_date}/${row.symbol}/${row.phase}`,row]));
    for(let i=0;i<part.length;i++) {
      const item=part[i], record=settlement ? item.record : item;
      const meta=result[i];
      requireReadback(meta?.success!==false && [0,1].includes(meta?.meta?.changes));
      const saved=savedByKey.get(`${record.date}/${record.symbol}/${record.phase}`);
      requireReadback(saved && (meta.meta.changes===0 || saved[field]===JSON.stringify(settlement ? item.actual : item)));
      const value=JSON.parse(saved[field]);
      if(settlement) validateActual(value,record); else await validateRecord(value,saved);
    }
  }
}

async function readLedger(db, date=null) {
  const {results} = await db.prepare(`SELECT p.trade_date,p.symbol,p.phase,p.status,p.record_json, s.actual_json
    FROM a_index_opening_predictions_v2 p LEFT JOIN a_index_opening_settlements_v2 s
    ON p.trade_date=s.trade_date AND p.symbol=s.symbol AND p.phase=s.phase
    ORDER BY p.trade_date DESC,p.symbol,p.phase`).all();
  const all = await Promise.all(results.map(async row => {
    const record = JSON.parse(row.record_json);
    await validateRecord(record,row);
    const actual = row.actual_json ? JSON.parse(row.actual_json) : null;
    if(actual) validateActual(actual,record);
    return {...record,actual,hit:record.status === 'frozen' && actual ? record.prediction === actual.direction : null};
  }));
  const dates = [...new Set(all.map(row=>row.date))].slice(0,60);
  return {status:'ok',rule:RULE,phases:PHASES,effective_date:EFFECTIVE_DATE,records:all.filter(row=>date ? row.date === date : dates.includes(row.date)),summary:summarizeRecords(all),dates,
    summary_scope:'lifetime',accuracy_unit:'percent',coverage_unit:'percent'};
}

function clock(ms) {
  const local = new Date(ms + 8*3600_000).toISOString();
  return {ms,date:local.slice(0,10),time:local.slice(11,16),iso:new Date(ms).toISOString()};
}
function checkedSnapshot(payload, current, cutoff) {
  if (payload?.source !== '腾讯行情' || !Array.isArray(payload.indices) || payload.indices.length !== 2) throw new Error('Invalid snapshot identity');
  return INDICES.map(index => {
    const matches = payload.indices.filter(row=>row?.symbol === index.symbol);
    if (matches.length !== 1 || matches[0].name !== index.name) throw new Error('Invalid index identity');
    const row = matches[0];
    if (typeof row.quoteAt !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$/.test(row.quoteAt) || row.quoteAt.slice(0,10) !== current.date ||
      !(Date.parse(row.quoteAt) <= current.ms) || !(Date.parse(row.quoteAt) >= Date.parse(`${current.date}T${cutoff}:00+08:00`))) throw new Error('Stale or future quote');
    if (!Array.isArray(row.days) || row.days.some(day=>!validDate(day?.date)) || new Set(row.days.map(day=>day.date)).size !== row.days.length) throw new Error('Invalid day identity');
    const day = row.days.find(day=>day.date === current.date);
    if (!day) throw new Error('Missing current session');
    return {...index,quoteAt:row.quoteAt,day};
  });
}
async function evidenceHash(evidence) {
  const bytes = await crypto.subtle.digest('SHA-256',new TextEncoder().encode(JSON.stringify(evidence)));
  return Array.from(new Uint8Array(bytes),b=>b.toString(16).padStart(2,'0')).join('');
}
function predictionInsert(db, record) {
  return db.prepare(`INSERT INTO a_index_opening_predictions_v2 (trade_date,symbol,phase,status,record_json)
    VALUES (?,?,?,?,?) ON CONFLICT(trade_date,symbol,phase) DO NOTHING`).bind(record.date,record.symbol,record.phase,record.status,JSON.stringify(record));
}

async function completeCalendar(db,current) {
  const first = await db.prepare('SELECT MIN(trade_date) AS first_date FROM a_index_opening_predictions_v2').first();
  const from = first?.first_date && first.first_date < EFFECTIVE_DATE ? first.first_date : EFFECTIVE_DATE;
  if(current.date < EFFECTIVE_DATE) return [];
  if (!validDate(from) || from > current.date) throw new Error('CN_A calendar unknown');
  const {results} = await db.prepare(`SELECT trade_date,is_open FROM market_calendar
    WHERE market = ? AND trade_date BETWEEN ? AND ? ORDER BY trade_date`).bind('CN_A',from,current.date).all();
  const calendar = new Map(results.map(row=>[row.trade_date,row.is_open]));
  const dates=[];
  for(let ms=Date.parse(from);ms<=Date.parse(current.date);ms+=86400_000) {
    const date = new Date(ms).toISOString().slice(0,10), weekday = new Date(ms).getUTCDay();
    const open = calendar.get(date);
    if ((weekday > 0 && weekday < 6 && ![0,1].includes(open)) || (calendar.has(date) && ![0,1].includes(open))) throw new Error('CN_A calendar unknown');
    if(open === 1) dates.push({trade_date:date});
  }
  return dates;
}

async function markElapsedMissing(db,current,dates) {
  const {results:existing}=await db.prepare('SELECT trade_date,symbol,phase FROM a_index_opening_predictions_v2').all();
  const keys=new Set(existing.map(row=>`${row.trade_date}/${row.symbol}/${row.phase}`));
  const records = dates.flatMap(({trade_date:date})=>INDICES.flatMap(index=>Object.entries(PHASES).filter(([phase,config])=>
    (date < current.date || current.time >= config.end) && !keys.has(`${date}/${index.symbol}/${phase}`)).map(([phase,config])=>({
    date,...index,phase,cutoff:config.cutoff,frozen_at:null,status:'missing',prediction:null,
    reason:MISSING_REASON,previous_close:null,cutoff_price:null,evidence_hash:null,evidence:null,actual:null,hit:null,
  }))));
  await verifiedWrite(db,records);
}

export function createPredictionHandlers({now=()=>Date.now(),snapshot=openingSnapshot}={}) {
  // Retired v1 has a fixed final coverage date; future clocks cannot extend its denominator.
  const legacy = createLegacyHandlers({now:()=>Math.min(now(),Date.parse('2026-11-30T23:59:59+08:00')),snapshot});
  async function onRequestGet({request,env}) {
    const url = new URL(request.url);
    if ([...url.searchParams.keys()].some(key=>!['date','version','latest'].includes(key)) || url.searchParams.getAll('date').length > 1 || (url.searchParams.has('date') && !validDate(url.searchParams.get('date')))) return json({error:'Invalid query'},400);
    // latest=1 returns only the newest ledger date's rows; the default response shape is unchanged.
    const latest = url.searchParams.has('latest');
    if (latest && (url.searchParams.getAll('latest').length > 1 || url.searchParams.get('latest') !== '1' || url.searchParams.has('date') || url.searchParams.has('version'))) return json({error:'Invalid query'},400);
    const versions=url.searchParams.getAll('version');
    if(versions.length>1 || (versions.length && ![RULE.version,'opening-momentum-v1'].includes(versions[0]))) return json({error:'Invalid query'},400);
    if(versions[0]==='opening-momentum-v1') {
      url.searchParams.delete('version');
      return legacy.onRequestGet({request:new Request(url,request),env});
    }
    if (!env?.DB) return unavailable('Prediction database unavailable');
    try {
      const current=clock(now()), dates=await completeCalendar(env.DB,current);
      const {results:stored}=await env.DB.prepare('SELECT trade_date,symbol,phase FROM a_index_opening_predictions_v2').all();
      const keys=new Set(stored.map(row=>`${row.trade_date}/${row.symbol}/${row.phase}`));
      if(stored.length && dates.some(({trade_date:date})=>INDICES.some(index=>Object.entries(PHASES).some(([phase,config])=>
        (date<current.date || current.time>=config.end) && !keys.has(`${date}/${index.symbol}/${phase}`))))) return unavailable('Lifetime evidence coverage unknown; elapsed records require authenticated audit');
      if (latest) {
        const full = await readLedger(env.DB,null);
        const newest = full.dates[0];
        return json({...full,records:newest ? full.records.filter(row=>row.date===newest) : []});
      }
      return json(await readLedger(env.DB,url.searchParams.get('date')));
    } catch(error) { return unavailable(error?.message === 'CN_A calendar unknown' ? 'CN_A calendar unknown' : 'Prediction schema unavailable; apply migration 0024'); }
  }
  async function onRequestPost({request,env}) {
    const token = env?.LOW_CHIP_SYNC_TOKEN;
    if (typeof token !== 'string' || !token.trim()) return unavailable('Writer authentication unavailable');
    if (request.headers.get('authorization') !== `Bearer ${token.trim()}`) return json({error:'Unauthorized'},401);
    if (new URL(request.url).search) return json({error:'POST accepts no query'},400);
    let body;
    try {
      const reader=request.body?.getReader();let length=0,text='';const decoder=new TextDecoder('utf-8',{fatal:true});
      if(!reader) return json({error:'Invalid JSON'},400);
      for(;;) {
        const {value,done}=await reader.read();if(done)break;
        length+=value.byteLength;
        if(length>1024) {void reader.cancel().catch(()=>{});return json({error:'Request body too large'},413);}
        text+=decoder.decode(value,{stream:true});
      }
      body=JSON.parse(text+decoder.decode());
    } catch { return json({error:'Invalid JSON'},400); }
    if (!body || Array.isArray(body) || Object.keys(body).length !== 1 || !['initial','confirm','final','settle'].includes(body.phase)) return json({error:'Only phase is accepted'},400);
    if (!env?.DB) return unavailable('Prediction database unavailable');
    const current = clock(now());
    try {
      if(current.date<EFFECTIVE_DATE) return json({...await readLedger(env.DB,current.date),skipped:'before_effective_date'});
      const calendar = await env.DB.prepare('SELECT is_open FROM market_calendar WHERE market = ? AND trade_date = ?').bind('CN_A',current.date).first();
      if (!calendar || ![0,1].includes(calendar.is_open)) return unavailable('CN_A calendar unknown');
      const dates = await completeCalendar(env.DB,current);
      if (calendar.is_open === 0) return json({...await readLedger(env.DB,current.date),skipped:'market_closed'});
      await markElapsedMissing(env.DB,current,dates);
      const settling = body.phase === 'settle';
      const config = settling ? {start:'15:08',end:'15:15',cutoff:'15:00'} : PHASES[body.phase];
      if (current.time < config.start || current.time >= config.end) return json({...await readLedger(env.DB,current.date),skipped:'outside_window'});
      const before = await readLedger(env.DB,current.date);
      const pending = before.records.filter(row=>row.actual === null);
      if (settling && !pending.length) return json(before);
      if (!settling && INDICES.every(index=>before.records.some(row=>row.symbol===index.symbol && row.phase===body.phase))) return json(before);
      const url = new URL('/api/public/v1/a-index-opening',request.url);
      const response = await snapshot({request:new Request(url,{headers:{accept:'application/json','cache-control':'no-cache'}}),env});
      if (!response.ok) return unavailable('Opening quote unavailable');
      const rows = checkedSnapshot(await response.json(),clock(now()),config.cutoff);
      if (settling) {
        const outcomes = pending.map(record => {
          const index = rows.find(row=>row.symbol === record.symbol);
          predictOpening(index.day,'final');
          if (record.status === 'frozen' && index.day.previousClose !== record.previous_close) throw new Error('Original prediction anchor changed');
          const previousClose = record.status === 'frozen' ? record.previous_close : index.day.previousClose;
          const close = index.day.close;
          const direction = classifyDirection(close,previousClose);
          return {record,actual:{close,previous_close:previousClose,change_pct:(close-previousClose)/previousClose*100,direction,settled_at:new Date(now()).toISOString()}};
        });
        const final = clock(now());
        if (final.date !== current.date || final.time < config.start || final.time >= config.end) return json({...await readLedger(env.DB,current.date),skipped:'outside_window'});
        await verifiedWrite(env.DB,outcomes,true);
        return json(await readLedger(env.DB,current.date));
      }
      const records = await Promise.all(rows.map(async index => {
        const prediction = predictOpening(index.day,body.phase);
        const evidence = {...prediction.evidence,quoteAt:index.quoteAt,source:'腾讯行情'};
        return {date:current.date,symbol:index.symbol,name:index.name,phase:body.phase,...prediction,evidence,evidence_hash:await evidenceHash(evidence),frozen_at:new Date(now()).toISOString(),status:'frozen',reason:null,actual:null,hit:null};
      }));
      const final = clock(now());
      if (final.date !== current.date || final.time < config.start || final.time >= config.end) return json({...await readLedger(env.DB,current.date),skipped:'outside_window'});
      await verifiedWrite(env.DB,records);
      return json(await readLedger(env.DB,current.date));
    } catch (error) {
      if (error?.message === 'CN_A calendar unknown') return unavailable('CN_A calendar unknown');
      if (error?.message === 'Ledger readback validation failed') return unavailable('Ledger readback validation failed');
      return unavailable(error?.message === 'Original prediction anchor changed' ? 'Original prediction anchor changed; settlement withheld' : 'Prediction storage or quote unavailable; verify migration 0024 and source');
    }
  }
  return {onRequestGet,onRequestPost};
}
export const {onRequestGet,onRequestPost} = createPredictionHandlers();
export function onRequest(context) {
  if (context.request.method === 'GET') return onRequestGet(context);
  if (context.request.method === 'POST') return onRequestPost(context);
  return json({error:'Method not allowed'},405);
}
