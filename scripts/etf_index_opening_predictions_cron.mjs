import { readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';

// Importing the module performs no file or network I/O. CLI alone supplies the real reader.
export async function readCliToken(read = readFile) {
  try {
    const text = await read('/root/.hermes/credentials/low-chip-sync.env', {encoding: 'utf8', signal: AbortSignal.timeout(2000)});
    if (typeof text !== 'string' || Buffer.byteLength(text) > 65536) throw new Error();
    const matches = text.split(/\r?\n/).filter(line => /^\s*(?:export\s+)?LOW_CHIP_SYNC_TOKEN\s*=/.test(line));
    if (matches.length !== 1) throw new Error();
    const raw = matches[0].replace(/^\s*(?:export\s+)?LOW_CHIP_SYNC_TOKEN\s*=\s*/, '');
    const match = /^(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^\s"']+))\s*(?:#.*)?$/.exec(raw);
    const value = match && (match[1] ?? match[2] ?? match[3]);
    if (!value || /[$`\\]/.test(value) || !/^[\x21-\x7e]+$/.test(value) || value.length > 8192) throw new Error();
    return value;
  } catch { throw new Error('Credential unavailable'); }
}

const PHASES = {
  initial: {start: '09:46', end: '09:49', title: '09:45 初判', cutoff:'09:45'},
  confirm: {start: '10:01', end: '10:04', title: '10:00 确认', cutoff:'10:00'},
  final: {start:'11:01',end:'11:04',title:'11:00 终判',cutoff:'11:00'},
  settle: {start: '15:08', end: '15:15', title: '15:00 结算'},
};
const tz = new Intl.DateTimeFormat('sv-SE', {timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'medium'});
const SKIP = Object.freeze({code: 0, text: ''});

const API = 'https://etf.peekabo.cc/api/public/v1/a-index-opening-predictions';
const SYMBOLS = [['sh000001', '上证指数'], ['sh000852', '中证1000']];
const TITLES = {initial: '初判', confirm: '确认', final:'终判'};
const STAGES = Object.keys(TITLES);
const DIRECTIONS = {up: '涨', down: '跌', flat: '平'};

const BLOCKER = {code: 1, text: 'STAGING BLOCKER：预测凭据、接口或读回证据暂不可验证'};
const positive = value => typeof value === 'number' && Number.isFinite(value) && value > 0;
const equal = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const near = (a, b) => typeof a === 'number' && Number.isFinite(a) && Math.abs(a - b) < 1e-7;
const timestamp = value => typeof value === 'string' && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?(?:Z|[+-]\d{2}:\d{2})$/.test(value) && Number.isFinite(Date.parse(value));

function validated(data, day) {
  if (data?.status !== 'ok' || data.rule?.version !== 'opening-momentum-v2' || data.rule.threshold_pct !== 0.2 ||
      typeof data.rule.target !== 'string' || typeof data.rule.method !== 'string' ||
      !Array.isArray(data.records) || data.records.length > 6 || !Array.isArray(data.summary) || data.summary.length !== 6 ||
      !Array.isArray(data.dates) || (data.records.length > 0 && !data.dates.includes(day))) throw new Error('Invalid ledger');
  const keys = new Set();
  for (const row of data.records) {
    const key = `${row?.symbol}:${row?.phase}`;
    if (row?.date !== day || !SYMBOLS.some(([symbol]) => symbol === row.symbol) || !Object.hasOwn(TITLES, row.phase) || keys.has(key)) throw new Error('Invalid rows');
    keys.add(key);
    if (!['frozen', 'missing'].includes(row.status) || row.cutoff !== PHASES[row.phase]?.cutoff) throw new Error('Invalid record');
    if (row.status === 'frozen' && (!Object.hasOwn(DIRECTIONS, row.prediction) || !positive(row.previous_close) || !positive(row.cutoff_price) ||
        !timestamp(row.frozen_at) || tz.format(new Date(row.frozen_at)).split(' ')[0] !== day ||
        !/^[a-f0-9]{64}$/i.test(row.evidence_hash))) throw new Error('Invalid evidence');
    if (row.status === 'missing' && (row.prediction !== null || typeof row.reason !== 'string' || !row.reason)) throw new Error('Invalid missing record');
    if (row.actual !== null && (!positive(row.actual?.close) || !Number.isFinite(row.actual?.change_pct) ||
        !Object.hasOwn(DIRECTIONS, row.actual.direction) || !timestamp(row.actual.settled_at))) throw new Error('Invalid settlement');
    if (row.status === 'frozen' && row.actual !== null && typeof row.hit !== 'boolean') throw new Error('Missing score');
    if (row.hit !== null && (row.status !== 'frozen' || !row.actual || typeof row.hit !== 'boolean' || row.hit !== (row.prediction === row.actual.direction))) throw new Error('Invalid hit');
  }
  const summaryKeys = new Set();
  for (const stat of data.summary) {
    const key = `${stat.symbol}:${stat.phase}`;
    if (!SYMBOLS.some(([symbol]) => symbol === stat.symbol) || !Object.hasOwn(TITLES, stat.phase) || summaryKeys.has(key) || !['expected', 'frozen', 'missing', 'settled', 'hits'].every(k => Number.isSafeInteger(stat[k]) && stat[k] >= 0) ||
        stat.frozen + stat.missing !== stat.expected || stat.settled > stat.frozen || stat.hits > stat.settled ||
        !(stat.settled ? near(stat.accuracy, stat.hits / stat.settled * 100) : stat.accuracy === null) ||
        !(stat.expected ? near(stat.coverage, stat.frozen / stat.expected * 100) : stat.coverage === null || stat.coverage === 0)) throw new Error('Invalid summary');
    summaryKeys.add(key);
  }
  return data;
}

function verified(post, get, day) {
  validated(post, day);
  validated(get, day);
  if (post.records.length !== get.records.length) throw new Error('Readback mismatch');
  for (const row of post.records) {
    const other = get.records.find(r => r.symbol === row.symbol && r.phase === row.phase);
    if (!other) throw new Error('Readback mismatch');
    for (const field of ['date', 'symbol', 'name', 'phase', 'cutoff', 'frozen_at', 'status', 'prediction', 'reason', 'previous_close', 'cutoff_price', 'evidence_hash', 'evidence', 'actual', 'hit']) {
      if (!equal(row[field], other[field])) throw new Error('Readback mismatch');
    }
  }
  if (!equal(post.rule, get.rule) || !equal(post.summary, get.summary)) throw new Error('Readback mismatch');
  return get;
}

const ICON = {up: '🔴', down: '🟢', flat: '⚪'};
const signedPct = value => `${value >= 0 ? '+' : ''}${value.toFixed(2)}%`;
const pctText = value => value === null ? '—' : `${value.toFixed(2)}%`;
const clockOf = iso => tz.format(new Date(iso)).split(' ')[1].slice(0, 5);

function report(data, day, phaseName) {
  const lines = [`📊 ETF 罗盘｜开盘方向预测 ${PHASES[phaseName].title}`,
    `📅 ${day}｜目标：收盘 vs 昨收｜平盘 ±${data.rule.threshold_pct.toFixed(2)}%｜${data.rule.version}`];
  let complete = true;
  let historicalMissing = false;
  const verdicts = [];
  const blocks = [];
  for (const [symbol, name] of SYMBOLS) {
    const frozen = STAGES.map(stage => data.records.find(r => r.symbol === symbol && r.phase === stage))
      .filter(row => row?.status === 'frozen');
    const lead = frozen.at(-1);
    if (lead) verdicts.push(`${ICON[lead.prediction] ?? '❔'} ${name} ${DIRECTIONS[lead.prediction] ?? '❔'}（${TITLES[lead.phase]}）`);
    const block = [`${lead ? (ICON[lead.prediction] ?? '❔') : '⚠️'} ${name}  ${symbol}`];
    const settled = data.records.find(row => row.symbol === symbol && row.actual)?.actual;
    const head = [];
    if (frozen[0]) head.push(`昨收 ${frozen[0].previous_close.toFixed(2)}`);
    if (settled) head.push(`收盘 ${settled.close.toFixed(2)}（${signedPct(settled.change_pct)}）${ICON[settled.direction] ?? '❔'} ${DIRECTIONS[settled.direction] ?? '❔'}`);
    if (head.length) block.push(`   ${head.join('｜')}`);
    const hitParts = [];
    const coverParts = [];
    let missingActual = false;
    for (const stage of STAGES) {
      const row = data.records.find(r => r.symbol === symbol && r.phase === stage);
      const stat = data.summary.find(s => s.symbol === symbol && s.phase === stage);
      if (row?.status === 'frozen') {
        const move = signedPct((row.cutoff_price - row.previous_close) / row.previous_close * 100);
        block.push(`   ${TITLES[stage]} ${ICON[row.prediction] ?? '❔'} ${DIRECTIONS[row.prediction] ?? '❔'}  ${row.cutoff} ${row.cutoff_price.toFixed(2)}（${move}）｜${clockOf(row.frozen_at)} 冻结`);
      } else if (phaseName === 'settle' && row?.status === 'missing') {
        block.push(`   ${TITLES[stage]} ⚠️ MISSING（未按时冻结）`);
        historicalMissing = true;
      } else {
        const pending = STAGES.indexOf(stage) > STAGES.indexOf(phaseName) && phaseName !== 'settle';
        if (pending) block.push(`   ${TITLES[stage]} ⏳ 待${PHASES[stage].cutoff}冻结`);
        else {block.push(`   ${TITLES[stage]} ⚠️ UNAVAILABLE（阶段证据缺失）`); complete = false;}
      }
      if (row?.actual) {
        const verdict = row.hit === null ? '未计分' : row.hit ? '命中 ✅' : '未命中 ❌';
        block[block.length - 1] += `｜结算 ${verdict}`;
      } else if (phaseName === 'settle') {
        missingActual = true;
        complete = false;
      }
      hitParts.push(`${TITLES[stage]} ${stat.hits}/${stat.settled} ${pctText(stat.accuracy)}`);
      coverParts.push(`${TITLES[stage]} ${stat.frozen}/${stat.expected} ${pctText(stat.coverage)}`);
    }
    if (missingActual) block.push('   实际收盘 UNAVAILABLE（结算待验证）');
    block.push(`   📈 累计命中  ${hitParts.join('｜')}`);
    block.push(`   📦 样本覆盖  ${coverParts.join('｜')}`);
    blocks.push(block.join('\n'));
  }
  if (verdicts.length) lines.push(`🧭 当前判断：${verdicts.join('　')}`);
  if (historicalMissing) lines.splice(2, 0, '⚠️ 历史覆盖警示：部分阶段未按时冻结，缺失预测保留且未计分');
  if (!complete) lines.splice(2, 0, 'STAGING BLOCKER：部分指数阶段或结算证据缺失');
  lines.push('━━━━━━━━━━━━━━━━━━');
  lines.push(blocks.join('\n\n'));
  lines.push('━━━━━━━━━━━━━━━━━━');
  lines.push('色标：🔴涨 🟢跌 ⚪平（红涨绿跌）');
  lines.push('🔗 复盘 https://etf.peekabo.cc/a-compass/opening/');
  return {code: complete ? 0 : 1, text: lines.join('\n')};
}

async function requestJSON(request, url, options, timeoutMs) {
  const controller = new AbortController();
  let timer;
  const deadline = new Promise((resolve, reject) => {
    timer = setTimeout(() => {controller.abort(); reject(new Error('Request deadline'));}, timeoutMs);
  });
  const operation = async () => {
    const response = await request(url, {...options, signal: controller.signal});
    if (!response.ok || !/^application\/json(?:\s*;|$)/i.test(response.headers.get('Content-Type') || '') || !response.body) throw new Error('API unavailable');
    const parts = [];
    let size = 0;
    for await (const part of response.body) {
      size += part.byteLength;
      if (size > 128 * 1024) throw new Error('Body limit');
      parts.push(part);
    }
    return JSON.parse(new TextDecoder('utf-8', {fatal: true}).decode(Buffer.concat(parts)));
  };
  try { return await Promise.race([operation(), deadline]); }
  finally {clearTimeout(timer); controller.abort();}
}

export async function run(phaseName, {now = () => new Date(), readToken, request, requestTimeoutMs = 6500} = {}) {
  const phase = Object.hasOwn(PHASES, phaseName) ? PHASES[phaseName] : null;
  if (!phase) return {code: 2, text: 'STAGING BLOCKER：预测阶段参数无效'};
  const [day, time] = tz.format(now()).split(' ');
  if (time.slice(0, 5) < phase.start || time.slice(0, 5) >= phase.end) return SKIP;
  const start = Date.parse(`${day}T${phase.start}:00+08:00`);
  const end = Date.parse(`${day}T${phase.end}:00+08:00`);
  const inWindow = () => {const ms = now().getTime(); return ms >= start && ms < end;};
  let token;
  try { token = await readToken(); } catch { return BLOCKER; }
  if (typeof token !== 'string' || !/^[\x21-\x7e]+$/.test(token) || token.length > 8192) return BLOCKER;
  if (!inWindow()) return SKIP;
  let best = null;
  let bestScore = -1;
  for (let attempt = 0; attempt < 3 && inWindow(); attempt++) {
    try {
      const timeout = Math.max(1, Math.min(6500, Number.isFinite(requestTimeoutMs) ? requestTimeoutMs : 6500, end - now().getTime()));
      if (!inWindow()) break;
      const post = await requestJSON(request, API, {method: 'POST', redirect: 'error',
        headers: {Authorization: `Bearer ${token}`, 'Content-Type': 'application/json'}, body: JSON.stringify({phase: phaseName})}, timeout);
      if (post?.status === 'skipped' || (post?.status === 'ok' && ['market_closed', 'outside_window'].includes(post.skipped))) return SKIP;
      const get = await requestJSON(request, `${API}?date=${day}&version=opening-momentum-v2`, {method: 'GET', redirect: 'error', headers: {'Cache-Control': 'no-cache'}}, timeout);
      const data = verified(post, get, day);
      const result = report(data, day, phaseName);
      const score = data.records.reduce((sum, row) => sum + (row.status === 'frozen' ? 1 : 0) + (row.actual ? 1 : 0), 0);
      if (score >= bestScore) {best = result; bestScore = score;}
      if (result.code === 0) return result;
    } catch { /* Only sanitized fixed messages cross the CLI boundary. */ }
  }
  return best || BLOCKER;
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const {code, text} = await run(process.argv[2], {readToken: readCliToken, request: fetch});
  if (text) console.log(text);
  process.exitCode = code;
}
