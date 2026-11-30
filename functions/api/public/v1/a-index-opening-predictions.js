import { onRequestGet as openingSnapshot } from './a-index-opening.js';
import { INDICES, PHASES, RULE, predictOpening, classifyDirection, summarizeRecords } from '../../../../src/lib/a-index-opening-predictions.js';

const json = (body, status=200) => Response.json(body,{status,headers:{'cache-control':'no-store'}});
const unavailable = reason => json({status:'UNAVAILABLE',reason},503);
function validDate(value) {
  return typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value) && Number.isFinite(Date.parse(value)) && new Date(value).toISOString().slice(0,10) === value;
}

async function readLedger(db, date=null) {
  const {results} = await db.prepare(`SELECT p.record_json, s.actual_json
    FROM a_index_opening_predictions p LEFT JOIN a_index_opening_settlements s
    ON p.trade_date=s.trade_date AND p.symbol=s.symbol AND p.phase=s.phase
    ORDER BY p.trade_date DESC,p.symbol,p.phase`).all();
  const all = results.map(row => {
    const record = JSON.parse(row.record_json);
    const actual = row.actual_json ? JSON.parse(row.actual_json) : null;
    return {...record,actual,hit:record.status === 'frozen' && actual ? record.prediction === actual.direction : null};
  });
  const dates = [...new Set(all.map(row=>row.date))].slice(0,60);
  return {status:'ok',rule:RULE,records:all.filter(row=>date ? row.date === date : dates.includes(row.date)),summary:summarizeRecords(all),dates,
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
  return db.prepare(`INSERT INTO a_index_opening_predictions (trade_date,symbol,phase,status,record_json)
    VALUES (?,?,?,?,?) ON CONFLICT(trade_date,symbol,phase) DO NOTHING`).bind(record.date,record.symbol,record.phase,record.status,JSON.stringify(record));
}

async function markElapsedMissing(db,current) {
  const first = await db.prepare('SELECT MIN(trade_date) AS first_date FROM a_index_opening_predictions').first();
  const {results:dates} = await db.prepare(`SELECT trade_date FROM market_calendar
    WHERE market = ? AND is_open = 1 AND trade_date BETWEEN ? AND ? ORDER BY trade_date`).bind('CN_A',first?.first_date || current.date,current.date).all();
  const records = dates.flatMap(({trade_date:date})=>INDICES.flatMap(index=>Object.entries(PHASES).filter(([,config])=>date < current.date || current.time >= config.end).map(([phase,config])=>({
    date,...index,phase,cutoff:config.cutoff,frozen_at:null,status:'missing',prediction:null,
    reason:'未在冻结窗口内生成预测（上线前/行情故障）',previous_close:null,cutoff_price:null,evidence_hash:null,evidence:null,actual:null,hit:null,
  }))));
  if (records.length) {
    // Bounded D1 batches also preserve old immutable winners under concurrent ticks.
    for (let i=0;i<records.length;i+=80) await db.batch(records.slice(i,i+80).map(record=>predictionInsert(db,record)));
    const {results:saved} = await db.prepare('SELECT trade_date,symbol,phase FROM a_index_opening_predictions').all();
    const keys = new Set(saved.map(row=>`${row.trade_date}/${row.symbol}/${row.phase}`));
    if (records.some(row=>!keys.has(`${row.date}/${row.symbol}/${row.phase}`))) throw new Error('Missing record readback failed');
  }
}

export function createPredictionHandlers({now=()=>Date.now(),snapshot=openingSnapshot}={}) {
  async function onRequestGet({request,env}) {
    const url = new URL(request.url);
    if ([...url.searchParams.keys()].some(key=>key !== 'date') || url.searchParams.getAll('date').length > 1 || (url.searchParams.has('date') && !validDate(url.searchParams.get('date')))) return json({error:'Invalid query'},400);
    if (!env?.DB) return unavailable('Prediction database unavailable');
    try { return json(await readLedger(env.DB,url.searchParams.get('date'))); }
    catch { return unavailable('Prediction schema unavailable; apply migration 0023'); }
  }
  async function onRequestPost({request,env}) {
    const token = env?.LOW_CHIP_SYNC_TOKEN;
    if (typeof token !== 'string' || !token.trim()) return unavailable('Writer authentication unavailable');
    if (request.headers.get('authorization') !== `Bearer ${token.trim()}`) return json({error:'Unauthorized'},401);
    if (new URL(request.url).search) return json({error:'POST accepts no query'},400);
    let body;
    try { body = await request.json(); } catch { return json({error:'Invalid JSON'},400); }
    if (!body || Array.isArray(body) || Object.keys(body).length !== 1 || !['initial','confirm','settle'].includes(body.phase)) return json({error:'Only phase is accepted'},400);
    if (!env?.DB) return unavailable('Prediction database unavailable');
    const current = clock(now());
    try {
      const calendar = await env.DB.prepare('SELECT is_open FROM market_calendar WHERE market = ? AND trade_date = ?').bind('CN_A',current.date).first();
      if (!calendar || ![0,1].includes(calendar.is_open)) return unavailable('CN_A calendar unknown');
      if (calendar.is_open === 0) return json({...await readLedger(env.DB,current.date),skipped:'market_closed'});
      await markElapsedMissing(env.DB,current);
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
          predictOpening(index.day,'confirm');
          if (record.status === 'frozen' && index.day.previousClose !== record.previous_close) throw new Error('Original prediction anchor changed');
          const previousClose = record.status === 'frozen' ? record.previous_close : index.day.previousClose;
          const close = index.day.close;
          const direction = classifyDirection(close,previousClose);
          return {record,actual:{close,previous_close:previousClose,change_pct:(close-previousClose)/previousClose*100,direction,settled_at:new Date(now()).toISOString()}};
        });
        const final = clock(now());
        if (final.date !== current.date || final.time < config.start || final.time >= config.end) return json({...await readLedger(env.DB,current.date),skipped:'outside_window'});
        await env.DB.batch(outcomes.map(({record,actual})=>env.DB.prepare(`INSERT INTO a_index_opening_settlements (trade_date,symbol,phase,actual_json)
          VALUES (?,?,?,?) ON CONFLICT(trade_date,symbol,phase) DO NOTHING`).bind(record.date,record.symbol,record.phase,JSON.stringify(actual))));
        const result = await readLedger(env.DB,current.date);
        if (outcomes.some(({record})=>!result.records.find(row=>row.symbol===record.symbol&&row.phase===record.phase)?.actual)) return unavailable('Settlement readback failed');
        return json(result);
      }
      const records = await Promise.all(rows.map(async index => {
        const prediction = predictOpening(index.day,body.phase);
        const evidence = {...prediction.evidence,quoteAt:index.quoteAt,source:'腾讯行情'};
        return {date:current.date,symbol:index.symbol,name:index.name,phase:body.phase,...prediction,evidence,evidence_hash:await evidenceHash(evidence),frozen_at:new Date(now()).toISOString(),status:'frozen',reason:null,actual:null,hit:null};
      }));
      const final = clock(now());
      if (final.date !== current.date || final.time < config.start || final.time >= config.end) return json({...await readLedger(env.DB,current.date),skipped:'outside_window'});
      await env.DB.batch(records.map(record=>predictionInsert(env.DB,record)));
      const result = await readLedger(env.DB,current.date);
      if (records.some(record=>!result.records.some(row=>row.symbol === record.symbol && row.phase === record.phase))) return unavailable('Prediction readback failed');
      return json(result);
    } catch (error) {
      if (error?.message === 'Missing record readback failed') return unavailable('Missing record readback failed');
      return unavailable(error?.message === 'Original prediction anchor changed' ? 'Original prediction anchor changed; settlement withheld' : 'Prediction storage or quote unavailable; verify migration 0023 and source');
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
