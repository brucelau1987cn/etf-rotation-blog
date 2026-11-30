const PATTERNS = {
  'up,up,up': '三高盘',
  'up,up,down': '两高盘',
  'up,down,up': '转折两点高盘',
  'up,down,down': '一高盘',
  'down,up,up': '一低盘',
  'down,up,down': '转折两点低盘',
  'down,down,up': '两低盘',
  'down,down,down': '三低盘',
};
const INDICES = [
  { symbol: 'sh000001', name: '上证指数' },
  { symbol: 'sh000852', name: '中证1000' },
];
const DIRECTION = { up: '高', down: '低', flat: '平' };
// The endpoint labels each completed five-minute bar by its closing time.
const TIMES = Array.from({ length: 18 }, (_, i) => {
  const minute = 570 + (i + 1) * 5;
  return `${String(Math.floor(minute / 60)).padStart(2, '0')}:${String(minute % 60).padStart(2, '0')}`;
});
const isPrice = (value) => Number.isFinite(value) && value > 0;
const isDate = (value) => typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value);
const direction = (value, reference) => value > reference ? 'up' : value < reference ? 'down' : 'flat';

function openingBars(day, count = 12) {
  const bars = [];
  if (!Array.isArray(day?.bars)) return bars;
  for (const time of TIMES.slice(0, count)) {
    const bar = day.bars[bars.length];
    if (!bar || bar.time !== time || ![bar.open, bar.high, bar.low, bar.close].every(isPrice)
      || bar.high < Math.max(bar.open, bar.close) || bar.low > Math.min(bar.open, bar.close)) break;
    bars.push(bar);
  }
  return bars;
}

const hasEvidence = (day, bars = openingBars(day)) => bars.length > 0 || isPrice(day.close);

export function aggregateOpeningBars(day, period = 5) {
  if (![5, 10, 30].includes(period)) return [];
  const size = period / 5;
  const bars = openingBars(day, size * 3);
  const result = [];
  for (let start = 0; start + size <= bars.length; start += size) {
    const group = bars.slice(start, start + size);
    result.push({ time: group.at(-1).time, open: group[0].open,
      high: Math.max(...group.map(bar => bar.high)), low: Math.min(...group.map(bar => bar.low)), close: group.at(-1).close });
  }
  return result;
}

export function classifyOpeningPattern(day, period = 5) {
  const bars = aggregateOpeningBars(day, period);
  if (!isPrice(day?.previousClose) || bars.length < 3) return { directions: [], label: '待补' };
  const references = [day.previousClose, bars[0].close, bars[1].close];
  const directions = bars.slice(0, 3).map((bar, i) => direction(bar.close, references[i]));
  return { directions, label: PATTERNS[directions.join(',')] || '含平' };
}

export function findBreakouts(day) {
  const bars = openingBars(day);
  if (bars.length < 3) return null;
  const firstThree = bars.slice(0, 3);
  const upper = Math.max(...firstThree.map((bar) => bar.high));
  const lower = Math.min(...firstThree.map((bar) => bar.low));
  const later = bars.slice(3);
  const evidence = (field, boundary, side) => {
    const first = (test) => {
      const bar = later.find((row) => test(row[field], boundary));
      return bar ? { time: bar.time, value: bar[field] } : null;
    };
    return {
      touch: first((value, level) => value === level),
      cross: first(side === 'up' ? (value, level) => value > level : (value, level) => value < level),
    };
  };
  return {
    upper, lower,
    upperWick: evidence('high', upper, 'up'), lowerWick: evidence('low', lower, 'down'),
    upperClose: evidence('close', upper, 'up'), lowerClose: evidence('close', lower, 'down'),
  };
}

function position(value, { upper, lower }) {
  if (value > upper) return '高于上沿';
  if (value < lower) return '低于下沿';
  if (value === upper && value === lower) return '触及上下沿';
  if (value === upper) return '触及上沿';
  if (value === lower) return '触及下沿';
  return '区间内';
}

export function buildIndexView(index, date) {
  const day = date && index.days.find((candidate) => candidate.date === date);
  if (!day) return { status: 'UNAVAILABLE' };
  const bars = openingBars(day, 18);
  if (!hasEvidence(day, bars)) return { status: 'UNAVAILABLE' };
  const previousClose = isPrice(day.previousClose) ? day.previousClose : null;
  const breakouts = findBreakouts(day);
  const phases = [
    { phase: 'initial', label: '初判', cutoff: '09:45', period: 5, count: 3 },
    { phase: 'confirm', label: '确认', cutoff: '10:00', period: 10, count: 6 },
    { phase: 'final', label: '终判', cutoff: '11:00', period: 30, count: 18 },
  ].map(config => ({ ...config, bars: aggregateOpeningBars(day, config.period), pattern: classifyOpeningPattern(day, config.period),
    cutoffPrice: bars.length >= config.count ? bars[config.count - 1].close : null,
    reason: [previousClose === null && '昨收待补', bars.length < config.count && `连续五分钟线 ${bars.length}/${config.count} · 三根${config.period}分钟线待补`].filter(Boolean).join(' · ') }));
  const change = isPrice(day.close) && previousClose !== null ? day.close - previousClose : null;
  return {
    status: 'AVAILABLE', date, previousClose, bars, breakouts, phases,
    pattern: classifyOpeningPattern(day),
    tenThirty: bars.length >= 12 ? { value: bars[11].close, position: position(bars[11].close, breakouts) } : null,
    close: isPrice(day.close) ? { value: day.close, change, changePct: change === null ? null : change / previousClose * 100 } : null,
  };
}

export function chartModel({ bars, previousClose, breakouts }) {
  if (!bars.length) return null;
  const points = [bars[0].open, ...bars.map((bar) => bar.close)];
  const prices = [...points, ...bars.flatMap((bar) => [bar.high, bar.low])];
  if (previousClose !== null) prices.push(previousClose);
  const max = Math.max(...prices), min = Math.min(...prices);
  const pad = Math.max((max - min) * .09, .001);
  const y = (value) => 164 - (value - (min - pad)) / (max - min + 2 * pad) * 152;
  const x = (minute) => 6 + minute / 90 * 588;
  return {
    endX: x(90), rangeStartX: x(15),
    points: points.map((value, i) => {
      const time = i ? bars[i - 1].time : '09:30';
      const minute = Number(time.slice(0, 2)) * 60 + Number(time.slice(3)) - 570;
      return { value, minute, time, x: x(minute), y: y(value) };
    }),
    baseline: previousClose === null ? null : { value: previousClose, y: y(previousClose) },
    upperY: breakouts ? y(breakouts.upper) : null,
    lowerY: breakouts ? y(breakouts.lower) : null,
  };
}

function readPayload(payload) {
  if (typeof payload?.source !== 'string' || !Array.isArray(payload.indices)) throw new Error('Invalid opening snapshot');
  const indices = INDICES.map((index) => {
    const row = payload.indices.find((candidate) => candidate?.symbol === index.symbol);
    return {
      ...index,
      quoteAt: typeof row?.quoteAt === 'string' && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$/.test(row.quoteAt) ? row.quoteAt : null,
      days: Array.isArray(row?.days) ? row.days.filter((day) => isDate(day?.date)) : [],
    };
  });
  const dates = [...new Set(indices.flatMap(({ days }) => days.map(({ date }) => date)))].sort().reverse();
  if (!indices.some(({ days }) => days.some((day) => hasEvidence(day)))) throw new Error('Empty opening snapshot');
  return { source: payload.source, indices, dates };
}

const priceFormat = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 3 });
const price = (value) => priceFormat.format(value);
const signed = (value, format) => `${value > 0 ? '+' : ''}${format(value)}`;
const quoteTime = (stamp) => stamp ? `${stamp.slice(0, 10)} ${stamp.slice(11, 19)}` : '待更新';

function dom(doc) {
  return (tag, value = '', className = '') => {
    const node = doc.createElement(tag);
    if (className) node.className = className;
    node.textContent = value;
    return node;
  };
}

function drawChart(doc, model, cutoff) {
  const el = dom(doc);
  const figure = el('figure', '', 'opening-figure');
  const svg = (tag, attrs) => {
    const node = doc.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
    return node;
  };
  const { points, baseline, endX, rangeStartX, upperY, lowerY } = model;
  const chart = svg('svg', { viewBox: '0 0 600 176', 'aria-hidden': 'true', class: 'opening-chart' });
  const line = (x1, y1, x2, y2, tone) => svg('line', { x1, y1, x2, y2, class: tone, 'vector-effect': 'non-scaling-stroke' });
  if (upperY !== null) {
    chart.append(svg('rect', { x: rangeStartX, y: upperY, width: endX - rangeStartX, height: lowerY - upperY, class: 'opening-band' }),
      line(rangeStartX, upperY, endX, upperY, 'opening-boundary'), line(rangeStartX, lowerY, endX, lowerY, 'opening-boundary'));
  }
  chart.append(line(rangeStartX, 0, rangeStartX, 176, 'opening-guide'));
  if (baseline) chart.append(line(points[0].x, baseline.y, endX, baseline.y, 'opening-baseline'));
  for (let i = 1; i < points.length; i++) {
    const a = points[i - 1], b = points[i];
    chart.append(line(a.x, a.y, b.x, b.y, `opening-trace ${direction(b.value, a.value)}`));
  }
  for (const { x, y } of [points[0], points.at(-1)]) chart.append(svg('circle', { cx: x, cy: y, r: 3, class: 'opening-dot' }));
  const axis = el('div', '', 'opening-axis');
  axis.setAttribute('aria-hidden', 'true');
  axis.append(...['09:30', '09:45', '10:00', '11:00'].map(time => el('span', time)));
  const caption = el('figcaption', `09:30 开盘 ${price(points[0].value)} · ${cutoff} 截点 ${price(points.at(-1).value)}`);
  figure.append(chart, axis, caption);
  return figure;
}

function eventText(side, { touch, cross }, complete) {
  const at = (event) => `${event.time} · ${price(event.value)}`;
  if (!cross && !touch) return complete ? '未触及' : '暂未触及';
  return [cross && `${side}破 ${at(cross)}`, touch && `触及 ${at(touch)}`].filter(Boolean).join('；');
}

function renderCard(doc, index, date, view, fallback = '') {
  const el = dom(doc);
  const card = el('article', '', 'card opening-index-card');
  const title = el('div', '', 'opening-card-head');
  const name = el('h2', index.name);
  name.append(el('span', index.symbol.slice(2), 'opening-symbol'));
  title.append(name);
  card.append(title);
  card.dataset.status = view.status;
  if (view.status === 'UNAVAILABLE') {
    card.append(el('strong', 'UNAVAILABLE', 'opening-unavailable'), el('p', fallback || `${date} 暂无该指数数据。`, 'opening-muted'));
    return card;
  }

  const { bars, phases, breakouts, previousClose, tenThirty, close } = view;
  const snapshot = el('p', `快照行情时间 ${quoteTime(index.quoteAt)}`, 'opening-muted opening-quote');
  card.append(snapshot);
  for (const phase of phases) {
    const shape = el('section', '', 'opening-shape');
    const verdict = el('div', '', 'opening-verdict');
    verdict.append(el('span', `${phase.cutoff} ${phase.label} · ${phase.period}分钟 × 3`, 'opening-muted'), el('strong', phase.pattern.label));
    shape.append(verdict);
    const directions = el('div', '', 'opening-directions');
    phase.bars.forEach((bar, i) => directions.append(el('span', `${bar.time} ${DIRECTION[phase.pattern.directions[i]] || '待判'}`, `opening-direction ${phase.pattern.directions[i] || 'pending'}`)));
    shape.append(directions, el('p', `截点价 ${phase.cutoffPrice === null ? '待补' : price(phase.cutoffPrice)}`, 'opening-muted'));
    if (phase.reason) shape.append(el('p', phase.reason, 'opening-muted'));
    card.append(shape);
  }
  if (bars.length) card.append(drawChart(doc, chartModel(view), bars.at(-1).time));
  else card.append(el('p', '分时待补：缺首根连续五分钟行情。', 'opening-chart-empty'));

  const metric = (label, value, className = '') => {
    const item = el('div', '', className);
    item.append(el('dt', label), el('dd', value));
    return item;
  };
  const levels = el('dl', '', 'opening-levels');
  levels.append(metric('昨收基准', previousClose === null ? '待补' : price(previousClose), 'is-baseline'),
    metric('前三根上沿', breakouts ? price(breakouts.upper) : '待补'),
    metric('前三根下沿', breakouts ? price(breakouts.lower) : '待补'));
  card.append(levels);

  const confirmation = el('section', '', 'opening-confirmation');
  confirmation.append(el('h3', '09:50–10:30 突破 · 辅助观察'));
  if (bars.length > 3) {
    const events = el('dl', '', 'opening-events');
    for (const [label, side, evidence] of [
      ['上沿 · 首次影线', '上', breakouts.upperWick], ['上沿 · 首次收盘', '上', breakouts.upperClose],
      ['下沿 · 首次影线', '下', breakouts.lowerWick], ['下沿 · 首次收盘', '下', breakouts.lowerClose],
    ]) events.append(metric(label, eventText(side, evidence, Boolean(tenThirty))));
    confirmation.append(events);
  } else {
    confirmation.append(el('p', bars.length < 3 ? '待补前三根区间及后续行情。' : '待第4根行情。', 'opening-muted'));
  }
  confirmation.append(el('p', tenThirty ? `10:30 收盘 ${price(tenThirty.value)} · ${tenThirty.position}`
    : `10:30 位置待补 · ${Math.min(bars.length, 12)}/12 根 · 辅助证据待补`, 'opening-position'));
  card.append(confirmation);

  const closing = el('div', '', 'opening-close');
  closing.append(el('h3', '15:00 实际收盘'));
  if (!close) closing.append(el('span', '待完整收盘证据', 'opening-muted'));
  else {
    closing.append(el('strong', price(close.value)));
    closing.append(close.change === null ? el('span', '昨收待补 · 涨跌待定', 'opening-muted')
      : el('span', `较昨收 ${signed(close.change, price)} 点 / ${signed(close.changePct, (pct) => pct.toFixed(2))}%`,
        `opening-change ${direction(close.change, 0)}`));
  }
  card.append(closing);
  return card;
}

export function createOpeningApp(root, fetchImpl = globalThis.fetch) {
  const doc = root.ownerDocument;
  const date = root.querySelector('[data-opening-date]');
  const cards = root.querySelector('[data-opening-cards]');
  const status = root.querySelector('[data-opening-status]');
  const source = root.querySelector('[data-opening-source]');
  const button = root.querySelector('[data-opening-refresh]');
  let snapshot = null;
  let inFlight = null;
  let historicalDate = null;

  const render = (refreshing = false) => {
    const selected = date.value;
    const { indices, dates } = snapshot;
    const views = indices.map((index) => buildIndexView(index, selected));
    const count = views.filter(({ status }) => status === 'AVAILABLE').length;
    status.textContent = refreshing ? `正在刷新 · 当前显示 ${selected} 上次取得的快照`
      : `${selected === dates[0] ? '最新快照日期' : '历史复盘'} ${selected} · ${count}/2 个指数有数据`;
    cards.replaceChildren(...indices.map((index, i) => renderCard(doc, index, selected, views[i])));
  };

  const load = async () => {
    try {
      const response = await fetchImpl('/api/public/v1/a-index-opening', { cache: 'no-store', signal: AbortSignal.timeout(12000) });
      if (!response.ok) throw new Error('Opening snapshot unavailable');
      snapshot = readPayload(await response.json());
      const el = dom(doc);
      date.replaceChildren(...snapshot.dates.map((value) => {
        const option = el('option', value);
        option.value = value;
        return option;
      }));
      if (!snapshot.dates.includes(historicalDate)) historicalDate = null;
      date.value = historicalDate || snapshot.dates[0];
      date.disabled = false;
      source.textContent = snapshot.source;
      render();
    } catch {
      snapshot = null;
      date.replaceChildren(dom(doc)('option', '日期暂不可用'));
      date.disabled = true;
      source.textContent = '腾讯行情';
      status.textContent = '刷新失败 · 行情暂不可用，请重试。';
      cards.replaceChildren(...INDICES.map((index) => renderCard(doc, index, null, { status: 'UNAVAILABLE' }, '本次行情暂不可用。')));
    }
  };

  const refresh = () => {
    if (inFlight) return inFlight;
    button.setAttribute('aria-disabled', 'true');
    cards.setAttribute('aria-busy', 'true');
    status.textContent = snapshot ? `正在刷新 · 当前显示 ${date.value} 上次取得的快照` : '正在加载行情…';
    inFlight = load().finally(() => {
      inFlight = null;
      button.setAttribute('aria-disabled', 'false');
      cards.setAttribute('aria-busy', 'false');
    });
    return inFlight;
  };
  date.addEventListener('change', () => {
    if (snapshot && snapshot.dates.includes(date.value)) {
      historicalDate = date.value === snapshot.dates[0] ? null : date.value;
      render(Boolean(inFlight));
    }
  });
  button.addEventListener('click', refresh);
  refresh();
  return { refresh };
}
