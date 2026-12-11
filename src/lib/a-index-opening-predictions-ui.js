import { PHASES as phasesV1, predictOpening as predictV1 } from './a-index-opening-predictions-v1.js';
import { PHASES as phasesV2, predictOpening as predictV2, classifyDirection } from './a-index-opening-predictions.js';
import { openingCommentary } from './a-index-opening-commentary.js';

const NAMES = { sh000001: '上证指数', sh000852: '中证1000' };
const VERSIONS = {
  'opening-momentum-v2': { initial: '09:45 初判 · 5分钟 × 3', confirm: '10:00 确认 · 10分钟 × 3', final: '11:00 终判 · 30分钟 × 3' },
  'opening-momentum-v1': { initial: '09:45 旧版初判', confirm: '10:30 旧版修正' },
};
const DIRECTIONS = { up: '涨', down: '跌', flat: '平' };
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const pct = value => Number.isFinite(value) ? `${value.toFixed(2)}%` : '—';
const stamp = value => {
  const ms = typeof value === 'string' ? Date.parse(value) : NaN;
  return Number.isFinite(ms) ? `${new Date(ms + 8 * 3600_000).toISOString().slice(0, 19).replace('T', ' ')} 北京时间` : '—';
};

function stampInWindow(value, date, start, end) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?(?:Z|[+-]\d{2}:\d{2})$/.test(value)) return false;
  const ms = Date.parse(value);
  return Number.isFinite(ms) && ms >= Date.parse(`${date}T${start}:00+08:00`)
    && ms < Date.parse(`${date}T${end}:00+08:00`);
}

function validFreeze(row, config) {
  return stampInWindow(row.frozen_at, row.date, config.start, config.end);
}

function validSettlement(row) {
  const { actual } = row;
  const anchor = actual?.previous_close;
  return Number.isFinite(anchor) && anchor > 0 && Number.isFinite(actual.close) && actual.close > 0
    && (row.status === 'missing' || anchor === row.previous_close)
    && actual.direction === classifyDirection(actual.close, anchor)
    && Number.isFinite(actual.change_pct) && actual.change_pct === (actual.close - anchor) / anchor * 100
    && stampInWindow(actual.settled_at, row.date, '15:08', '15:15');
}

function validEvidence(row, config, predict) {
  try {
    if (!Array.isArray(row.evidence?.bars) || row.evidence.bars.length !== config.count) return false;
    const expected = predict({ previousClose: row.previous_close, bars: row.evidence.bars }, row.phase);
    const pattern = row.evidence.pattern;
    if (row.prediction !== expected.prediction || row.cutoff_price !== expected.cutoff_price
      || pattern?.label !== expected.evidence.pattern.label || !Array.isArray(pattern.directions)
      || pattern.directions.length !== 3 || pattern.directions.some((value, i) => value !== expected.evidence.pattern.directions[i])) return false;
    if (expected.evidence.period_bars) {
      const bars = row.evidence.period_bars;
      return Array.isArray(bars) && bars.length === 3 && bars.every((bar, i) =>
        ['time', 'open', 'high', 'low', 'close'].every(key => bar?.[key] === expected.evidence.period_bars[i][key]));
    }
    return true;
  } catch {
    return false;
  }
}

// This panel reads the durable ledger independently from the volatile market snapshot.
export function createPredictionApp(root, fetchImpl = globalThis.fetch) {
  const doc = root.ownerDocument;
  const version = root.querySelector('[data-prediction-version]');
  if (version) version.value = Object.hasOwn(VERSIONS, version.value) ? version.value : 'opening-momentum-v2';
  const currentVersion = () => version?.value || 'opening-momentum-v2';
  const date = root.querySelector('[data-prediction-date]');
  const records = root.querySelector('[data-prediction-records]');
  const summary = root.querySelector('[data-prediction-summary]');
  const daily = root.querySelector('[data-prediction-daily]');
  const status = root.querySelector('[data-prediction-status]');
  const button = root.querySelector('[data-prediction-refresh]');
  const el = (tag, text = '', className = '') => {
    const node = doc.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  // Stage commentary: one-line transition when the tone continues; full text in a disclosure.
  const commentary = note => {
    const { tone, headline, transition, evidence, watch, verdict, continued } = note;
    const body = el('p', `${continued ? '' : transition}${evidence}${watch}${verdict}`, 'prediction-narrative-body');
    const title = el('p', headline, `prediction-narrative prediction-verdict ${tone}`);
    const box = el('details', '', 'prediction-commentary');
    if (continued) box.append(el('summary', transition), title, body);
    else box.append(el('summary', '盘面短评'), title, body);
    box.open = !continued;
    return box;
  };
  let payload;
  let inFlight;
  let loadingVersion;
  let generation = 0;
  const render = () => {
    const PHASES = VERSIONS[payload.rule.version];
    const rows = payload.records.filter(row => row.date === date.value);
    const verified = new Set(daily ? rows.filter(validSettlement) : []);
    const isScored = row => row.status === 'frozen' && typeof row.hit === 'boolean'
      && (!daily || (verified.has(row) && row.hit === (row.prediction === row.actual.direction)));
    if (daily) {
      const frozen = rows.filter(row => row.status === 'frozen');
      const scored = frozen.filter(isScored);
      const hits = scored.filter(row => row.hit).length;
      const missing = rows.length - frozen.length;
      const pending = frozen.filter(row => row.actual === null && row.hit === null).length;
      const unscored = frozen.length - scored.length - pending;
      const absent = Object.keys(NAMES).length * Object.keys(PHASES).length - rows.length;
      daily.textContent = date.value ? `当日准确率 ${pct(scored.length ? hits / scored.length * 100 : NaN)}（${hits}/${scored.length}） · 缺失 ${missing} · 待结算 ${pending}${unscored ? ` · 无法计分 ${unscored}` : ''}${absent ? ` · 暂无记录 ${absent}` : ''}` : '';
    }
    records.replaceChildren(...Object.entries(NAMES).map(([symbol, name]) => {
      const card = el('article', '', 'prediction-card');
      card.append(el('h3', name));
      let prior = null;
      for (const [phase, label] of Object.entries(PHASES)) {
        const row = rows.find(row => row.symbol === symbol && row.phase === phase);
        const block = el('div', '', 'prediction-row');
        block.append(el('strong', label));
        if (!row) block.append(el('p', '待阶段记录 · 当前查询范围暂无冻结台账'));
        else if (row.status === 'missing') block.append(el('p', `缺失 · ${row.reason || '当日阶段缺少按时冻结记录'}`));
        else if (row.status === 'frozen' && DIRECTIONS[row.prediction]) {
          const verdict = el('p', '', 'prediction-line');
          verdict.append(el('span', `预测 ${DIRECTIONS[row.prediction]}`, `prediction-verdict ${row.prediction}`));
          const move = Number.isFinite(row.cutoff_price) && row.previous_close > 0 ? pct((row.cutoff_price / row.previous_close - 1) * 100) : null;
          if (move) verdict.append(el('span', ` · 截点 ${row.cutoff_price} · 较昨收 ${move}`));
          const actual = (daily ? verified.has(row) : row.actual) ? row.actual : null;
          if (actual) {
            verdict.append(el('span', ` · `), el('span', `实际 ${DIRECTIONS[actual.direction] || 'UNAVAILABLE'} ${pct(actual.change_pct)}`, `prediction-verdict ${DIRECTIONS[actual.direction] ? actual.direction : 'flat'}`), el('span', ` · ${isScored(row) ? (row.hit ? '命中' : '未命中') : 'UNAVAILABLE（计分证据待核验）'}`, 'prediction-hit'));
          } else if (daily && (row.actual !== null || row.hit !== null)) {
            verdict.append(el('span', ' · 实际 UNAVAILABLE（结算证据待核验）'));
          } else verdict.append(el('span', ' · 待结算'));
          block.append(verdict);
          if (payload.rule.version === 'opening-momentum-v2') {
            const note = openingCommentary(row, prior);
            if (note) block.append(commentary(note));
          }
          const evidence = daily ? el('details') : block;
          if (daily) evidence.append(el('summary', '查看证据'));
          evidence.append(el('p', `冻结 ${stamp(row.frozen_at)} · 截点 ${row.cutoff_price ?? '—'} · 昨收 ${row.previous_close ?? '—'}`));
          if (row.evidence_hash) evidence.append(el('p', `证据 SHA-256 ${row.evidence_hash}`, 'prediction-hash'));
          if (actual) evidence.append(el('p', `结算 ${stamp(actual.settled_at)} · 收盘 ${actual.close ?? '—'}`));
          if (daily) block.append(evidence);
        } else block.append(el('p', 'UNAVAILABLE · 预测记录未通过显示条件'));
        if (row?.status === 'missing' && (daily ? verified.has(row) : row.actual)) block.append(el('p', `实际 ${DIRECTIONS[row.actual.direction] || 'UNAVAILABLE'} ${pct(row.actual.change_pct)} · 缺失样本单列`));
        if (row && !daily) {
          const scored = row.status === 'frozen' && typeof row.hit === 'boolean';
          const hits = scored && row.hit ? 1 : 0;
          block.append(el('p', `当日准确率 ${scored ? pct(hits * 100) : '—'}（${hits}/${scored ? 1 : 0} 已结算有效样本） · 缺失 ${row.status === 'missing' ? 1 : 0} · 待结算 ${row.status === 'frozen' && !scored ? 1 : 0}`));
        }
        card.append(block);
        prior = row?.status === 'frozen' ? row : null;
      }
      return card;
    }));
    summary.replaceChildren(el('h3', '累计准确率与覆盖率'), ...payload.summary.map(row => el('p', `${NAMES[row.symbol] || row.symbol} · ${PHASES[row.phase] || row.phase}：准确率 ${pct(row.accuracy)}（命中 ${row.hits}/${row.settled} 已结算有效样本） · 覆盖率 ${pct(row.coverage)} · 有效预测 ${row.frozen} · 缺失 ${row.missing} · 应有 ${row.expected}`)));
    const label = version ? ` · 规则版本 ${payload.rule.version}` : '';
    status.textContent = payload.dates.length ? `冻结台账 ${date.value}${label}` : '台账已启用 · 等待首个交易阶段记录 · 有效样本 0';
  };
  const load = async (requestedVersion, ticket, selectedDate = '') => {
    try {
      const params = new URLSearchParams();
      if (requestedVersion === 'opening-momentum-v1') params.set('version', 'opening-momentum-v1');
      else if (daily) { if (selectedDate) params.set('date', selectedDate); else params.set('latest', '1'); }
      const query = params.toString() ? `?${params}` : '';
      const response = await fetchImpl(`/api/public/v1/a-index-opening-predictions${query}`, { cache: 'no-store', signal: AbortSignal.timeout(12000) });
      const next = await response.json();
      if (ticket !== generation || currentVersion() !== requestedVersion) return;
      if (!response.ok || next.status !== 'ok') throw new Error(next.reason || '预测台账暂不可用');
      if (!Array.isArray(next.records) || !Array.isArray(next.summary) || !Array.isArray(next.dates) || !next.rule?.version) throw new Error('预测台账响应结构无效');
      if ([...next.records, ...next.summary].some(row => typeof row?.symbol !== 'string' || typeof row.phase !== 'string')
        || next.records.some(row => typeof row.date !== 'string')) throw new Error('阶段台账标识无效，台账已隔离');
      if (next.rule.version !== requestedVersion || [...next.records, ...next.summary].some(row =>
        !Object.hasOwn(VERSIONS[requestedVersion], row.phase) || (row.rule_version && row.rule_version !== requestedVersion))) throw new Error('规则版本不匹配，台账已隔离');
      const phases = requestedVersion === 'opening-momentum-v1' ? phasesV1 : phasesV2;
      const predict = requestedVersion === 'opening-momentum-v1' ? predictV1 : predictV2;
      if (next.records.some(row => row.cutoff !== phases[row.phase].cutoff)) throw new Error('阶段截点证据不匹配，台账已隔离');
      if (next.records.some(row => row.status === 'frozen' && !validFreeze(row, phases[row.phase]))) throw new Error('阶段冻结窗口证据无效，台账已隔离');
      if (next.records.some(row => row.status === 'frozen' && !validEvidence(row, phases[row.phase], predict))) throw new Error('阶段行情证据无效，台账已隔离');
      if (daily && (next.records.some(row => !Object.hasOwn(NAMES, row.symbol) || !next.dates.includes(row.date) || !['frozen', 'missing'].includes(row.status))
        || new Set(next.records.map(row => JSON.stringify([row.date, row.symbol, row.phase]))).size !== next.records.length)) throw new Error('阶段台账记录重复或无效，台账已隔离');
      // Only the current v2 view requests a single date; a legacy v1 response legitimately spans many dates.
      const requestedDate = requestedVersion === 'opening-momentum-v1' ? '' : selectedDate;
      if (daily && requestedDate && next.records.some(row => row.date !== requestedDate)) throw new Error('台账日期与请求不一致，台账已隔离');
      const selected = date.value;
      payload = next;
      date.replaceChildren(...next.dates.map(value => { const option = el('option', value); option.value = value; return option; }));
      date.value = next.dates.includes(selected) ? selected : next.dates[0] || '';
      date.disabled = !next.dates.length;
      render();
    } catch (error) {
      if (ticket !== generation || currentVersion() !== requestedVersion) return;
      payload = null;
      records.replaceChildren();
      summary.replaceChildren();
      if (daily) daily.textContent = '';
      date.replaceChildren();
      date.disabled = true;
      status.textContent = `UNAVAILABLE · ${error.message}`;
    }
  };
  const refresh = () => {
    const requestedVersion = currentVersion();
    if (inFlight && loadingVersion === requestedVersion) return inFlight;
    loadingVersion = requestedVersion;
    status.textContent = '正在查询冻结台账…';
    button.setAttribute('aria-disabled', 'true');
    const request = load(requestedVersion, ++generation, daily && DATE_RE.test(date.value) ? date.value : '').finally(() => { if (inFlight === request) { inFlight = null; button.setAttribute('aria-disabled', 'false'); } });
    inFlight = request;
    return inFlight;
  };
  // Current view: a date missing from the loaded payload is fetched on demand instead of pre-loading all 60 days.
  const selectDate = () => {
    const value = date.value;
    if (!DATE_RE.test(value)) return;
    // Invalidate any in-flight response for another date before re-rendering the loaded one.
    if (payload?.records.some(row => row.date === value)) { ++generation; render(); return; }
    status.textContent = '正在查询冻结台账…';
    load(currentVersion(), ++generation, value);
  };
  date.addEventListener('change', () => {
    if (daily) selectDate();
    else if (payload && payload.dates.includes(date.value)) render();
  });
  version?.addEventListener('change', () => { payload = null; records.replaceChildren(); summary.replaceChildren(); if (daily) daily.textContent = ''; date.replaceChildren(); date.value = ''; date.disabled = true; return refresh(); });
  button.addEventListener('click', refresh);
  refresh();
  return { refresh };
}
