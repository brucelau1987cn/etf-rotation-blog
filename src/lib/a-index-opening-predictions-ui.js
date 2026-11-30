const NAMES = { sh000001: '上证指数', sh000852: '中证1000' };
const VERSIONS = {
  'opening-momentum-v2': { initial: '09:45 初判 · 5分钟 × 3', confirm: '10:00 确认 · 10分钟 × 3', final: '11:00 终判 · 30分钟 × 3' },
  'opening-momentum-v1': { initial: '09:45 旧版初判', confirm: '10:30 旧版修正' },
};
const DIRECTIONS = { up: '涨', down: '跌', flat: '平' };
const pct = value => Number.isFinite(value) ? `${value.toFixed(2)}%` : '—';
const stamp = value => {
  const ms = typeof value === 'string' ? Date.parse(value) : NaN;
  return Number.isFinite(ms) ? `${new Date(ms + 8 * 3600_000).toISOString().slice(0, 19).replace('T', ' ')} 北京时间` : '—';
};

// This panel reads the durable ledger independently from the volatile market snapshot.
export function createPredictionApp(root, fetchImpl = globalThis.fetch) {
  const doc = root.ownerDocument;
  const version = root.querySelector('[data-prediction-version]');
  version.value = VERSIONS[version.value] ? version.value : 'opening-momentum-v2';
  const date = root.querySelector('[data-prediction-date]');
  const records = root.querySelector('[data-prediction-records]');
  const summary = root.querySelector('[data-prediction-summary]');
  const status = root.querySelector('[data-prediction-status]');
  const button = root.querySelector('[data-prediction-refresh]');
  const el = (tag, text = '', className = '') => {
    const node = doc.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  let payload;
  let inFlight;
  let loadingVersion;
  let generation = 0;
  const render = () => {
    const PHASES = VERSIONS[payload.rule.version];
    const rows = payload.records.filter(row => row.date === date.value);
    records.replaceChildren(...Object.entries(NAMES).map(([symbol, name]) => {
      const card = el('article', '', 'prediction-card');
      card.append(el('h3', name));
      for (const [phase, label] of Object.entries(PHASES)) {
        const row = rows.find(row => row.symbol === symbol && row.phase === phase);
        const block = el('div', '', 'prediction-row');
        block.append(el('strong', label));
        if (!row) block.append(el('p', '待阶段记录 · 当前查询范围暂无冻结台账'));
        else if (row.status === 'missing') block.append(el('p', `缺失 · ${row.reason || '当日阶段缺少按时冻结记录'}`));
        else if (row.status === 'frozen' && DIRECTIONS[row.prediction]) {
          const verdict = el('p');
          verdict.append(el('span', `预测 ${DIRECTIONS[row.prediction]}`, `prediction-verdict ${row.prediction}`));
          if (row.actual) {
            verdict.append(el('span', ` · `), el('span', `实际 ${DIRECTIONS[row.actual.direction] || 'UNAVAILABLE'} ${pct(row.actual.change_pct)}`, `prediction-verdict ${DIRECTIONS[row.actual.direction] ? row.actual.direction : 'flat'}`), el('span', ` · ${row.hit === true ? '命中' : row.hit === false ? '未命中' : 'UNAVAILABLE（计分证据待核验）'}`));
          } else verdict.append(el('span', ' · 待结算'));
          block.append(verdict);
          block.append(el('p', `冻结 ${stamp(row.frozen_at)} · 截点 ${row.cutoff_price ?? '—'} · 昨收 ${row.previous_close ?? '—'}`));
          if (row.evidence_hash) block.append(el('p', `证据 SHA-256 ${row.evidence_hash}`, 'prediction-hash'));
          if (row.actual) block.append(el('p', `结算 ${stamp(row.actual.settled_at)} · 收盘 ${row.actual.close ?? '—'}`));
        } else block.append(el('p', 'UNAVAILABLE · 预测记录未通过显示条件'));
        if (row?.status === 'missing' && row.actual) block.append(el('p', `实际 ${DIRECTIONS[row.actual.direction] || 'UNAVAILABLE'} ${pct(row.actual.change_pct)} · 缺失样本单列`));
        if (row) {
          const scored = row.status === 'frozen' && typeof row.hit === 'boolean';
          const hits = scored && row.hit ? 1 : 0;
          block.append(el('p', `当日准确率 ${scored ? pct(hits * 100) : '—'}（${hits}/${scored ? 1 : 0} 已结算有效样本） · 缺失 ${row.status === 'missing' ? 1 : 0} · 待结算 ${row.status === 'frozen' && !scored ? 1 : 0}`));
        }
        card.append(block);
      }
      return card;
    }));
    summary.replaceChildren(el('h3', '累计准确率与覆盖率'), ...payload.summary.map(row => el('p', `${NAMES[row.symbol] || row.symbol} · ${PHASES[row.phase] || row.phase}：准确率 ${pct(row.accuracy)}（命中 ${row.hits}/${row.settled} 已结算有效样本） · 覆盖率 ${pct(row.coverage)} · 有效预测 ${row.frozen} · 缺失 ${row.missing} · 应有 ${row.expected}`)));
    status.textContent = payload.dates.length ? `冻结台账 ${date.value} · 累计统计按规则版本 ${payload.rule.version}` : '台账已启用 · 等待首个交易阶段记录 · 有效样本 0';
  };
  const load = async (requestedVersion, ticket) => {
    const selected = date.value;
    try {
      const query = requestedVersion === 'opening-momentum-v1' ? '?version=opening-momentum-v1' : '';
      const response = await fetchImpl(`/api/public/v1/a-index-opening-predictions${query}`, { cache: 'no-store', signal: AbortSignal.timeout(12000) });
      const next = await response.json();
      if (ticket !== generation || version.value !== requestedVersion) return;
      if (!response.ok || next.status !== 'ok') throw new Error(next.reason || '预测台账暂不可用');
      if (!Array.isArray(next.records) || !Array.isArray(next.summary) || !Array.isArray(next.dates) || !next.rule?.version) throw new Error('预测台账响应结构无效');
      if (next.rule.version !== requestedVersion || [...next.records, ...next.summary].some(row =>
        !VERSIONS[requestedVersion][row.phase] || (row.rule_version && row.rule_version !== requestedVersion))) throw new Error('规则版本不匹配，台账已隔离');
      payload = next;
      date.replaceChildren(...next.dates.map(value => { const option = el('option', value); option.value = value; return option; }));
      date.value = next.dates.includes(selected) ? selected : next.dates[0] || '';
      date.disabled = !next.dates.length;
      render();
    } catch (error) {
      if (ticket !== generation || version.value !== requestedVersion) return;
      payload = null;
      records.replaceChildren();
      summary.replaceChildren();
      date.replaceChildren();
      date.disabled = true;
      status.textContent = `UNAVAILABLE · ${error.message}`;
    }
  };
  const refresh = () => {
    const requestedVersion = version.value;
    if (inFlight && loadingVersion === requestedVersion) return inFlight;
    loadingVersion = requestedVersion;
    status.textContent = '正在查询冻结台账…';
    button.setAttribute('aria-disabled', 'true');
    const request = load(requestedVersion, ++generation).finally(() => { if (inFlight === request) { inFlight = null; button.setAttribute('aria-disabled', 'false'); } });
    inFlight = request;
    return inFlight;
  };
  date.addEventListener('change', () => { if (payload && payload.dates.includes(date.value)) render(); });
  version.addEventListener('change', () => { payload = null; records.replaceChildren(); summary.replaceChildren(); date.disabled = true; return refresh(); });
  button.addEventListener('click', refresh);
  refresh();
  return { refresh };
}
