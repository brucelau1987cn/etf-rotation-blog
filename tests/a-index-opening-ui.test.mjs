import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const moduleUrl = new URL('../src/lib/a-index-opening.js', import.meta.url);
const pageUrl = new URL('../src/pages/a-compass/opening.astro', import.meta.url);
const subnavUrl = new URL('../src/components/AStockSubnav.astro', import.meta.url);
const symbols = ['sh000001', 'sh000852'];
const latest = '2026-11-27';
const older = '2026-11-26';
const times = ['09:35', '09:40', '09:45', '09:50', '09:55', '10:00', '10:05', '10:10', '10:15', '10:20', '10:25', '10:30'];
const bar = (i, open, high, low, close) => ({ time: times[i], open, high, low, close });
const inside = (i) => bar(i, 102, 103, 101, 102);
const opening = [bar(0, 101, 103, 99, 101), bar(1, 101, 105, 100, 102), bar(2, 102, 104, 98, 103)];
const sampleDay = { date: latest, previousClose: 100, bars: opening, close: null };
const quoteAt = `${latest}T09:46:00+08:00`;
const fullTimes = Array.from({ length: 18 }, (_, i) => {
  const minutes = 570 + (i + 1) * 5;
  return `${String(Math.floor(minutes / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`;
});
const fullBars = fullTimes.map((time, i) => ({ time, open: 100 + i, high: 104 + i, low: 98 + i, close: 101 + i }));

test('aggregates three anchored periods with first open, extrema and last close, isolated at each cutoff', async () => {
  const { aggregateOpeningBars, classifyOpeningPattern } = await import(moduleUrl);
  assert.equal(typeof aggregateOpeningBars, 'function');
  for (const [period, count] of [[5, 3], [10, 6], [30, 18]]) {
    const day = { previousClose: 100, bars: fullBars };
    const grouped = aggregateOpeningBars(day, period);
    assert.equal(grouped.length, 3);
    assert.deepEqual(grouped[0], { time: fullTimes[period / 5 - 1], open: 100, high: 103 + period / 5, low: 98, close: 100 + period / 5 });
    assert.equal(grouped.at(-1).time, fullTimes[count - 1]);
    assert.deepEqual(aggregateOpeningBars({ ...day, bars: [...fullBars.slice(0, count), { time: 'bad', close: 99999 }] }, period), grouped);
    assert.equal(classifyOpeningPattern(day, period).label, '三高盘');
    const hole = fullBars.filter((_, i) => i !== 1);
    assert.ok(aggregateOpeningBars({ ...day, bars: hole }, period).length < 3);
    assert.equal(classifyOpeningPattern({ ...day, bars: hole }, period).label, '待补');
  }
  assert.deepEqual(aggregateOpeningBars({ bars: fullBars }, 15), []);
});
const oldDay = { ...sampleDay, date: older, close: 97.125 };
const payload = {
  source: '腾讯行情',
  indices: [
    { symbol: symbols[0], name: '上证指数', quoteAt, days: [oldDay, sampleDay] },
    { symbol: symbols[1], name: '中证1000', quoteAt: null, days: [oldDay] },
  ],
};

test('classifies all eight opening patterns from sequential closes, independently of the bar open', async () => {
  const { classifyOpeningPattern } = await import(moduleUrl);
  const expected = ['三高盘', '两高盘', '转折两点高盘', '一高盘', '一低盘', '转折两点低盘', '两低盘', '三低盘'];
  for (const [mask, name] of expected.entries()) {
    let close = sampleDay.previousClose;
    const bars = times.slice(0, 3).map((_, i) => bar(i, 107, 108, 90, close += mask & (4 >> i) ? -1 : 1));
    assert.equal(classifyOpeningPattern({ ...sampleDay, bars }).label, name);
  }
});

test('any equal pair yields 含平, while missing evidence yields 待补', async () => {
  const { classifyOpeningPattern } = await import(moduleUrl);
  for (const zero of [0, 1, 2]) {
    let close = sampleDay.previousClose;
    const bars = times.slice(0, 3).map((_, i) => bar(i, 106, 108, 90, close += i === zero ? 0 : 1));
    const result = classifyOpeningPattern({ ...sampleDay, bars });
    assert.equal(result.label, '含平');
    assert.equal(result.directions[zero], 'flat');
  }
  assert.equal(classifyOpeningPattern({ ...sampleDay, previousClose: null }).label, '待补');
  assert.equal(classifyOpeningPattern({ ...sampleDay, bars: opening.slice(0, 2) }).label, '待补');
});

test('tests upper and lower wicks and closes independently; equality is a touch', async () => {
  const { findBreakouts } = await import(moduleUrl);
  const bars = [...opening, bar(3, 103, 105, 98, 105), bar(4, 105, 108, 96, 98), bar(5, 98, 108, 96, 97), bar(6, 97, 108, 96, 107)];
  const evidence = findBreakouts({ ...sampleDay, bars });
  assert.deepEqual([evidence.upper, evidence.lower], [105, 98]);
  for (const [key, touch, cross] of [
    ['upperWick', '09:50', '09:55'], ['lowerWick', '09:50', '09:55'],
    ['upperClose', '09:50', '10:05'], ['lowerClose', '09:55', '10:00'],
  ]) {
    assert.equal(evidence[key].touch.time, touch, key);
    assert.equal(evidence[key].cross.time, cross, key);
  }
  assert.equal(findBreakouts(sampleDay).upperWick.cross, null);
});

test('keeps the genuine contiguous m5 prefix through 11:00 while auxiliary position stays at 10:30', async () => {
  const { buildIndexView } = await import(moduleUrl);
  const makeView = (bars) => buildIndexView({ days: [{ ...sampleDay, bars }] }, latest);
  assert.deepEqual(makeView([...opening.slice(0, 2), inside(3), inside(4)]).bars.map(({ time }) => time), ['09:35', '09:40']);
  assert.deepEqual(makeView([{ ...opening[0], close: 0 }, ...opening.slice(1)]), { status: 'UNAVAILABLE' });
  assert.equal(makeView([...opening, ...times.slice(3, 11).map((_, i) => inside(i + 3))]).tenThirty, null);
  const bars = [...opening, ...times.slice(3, 11).map((_, i) => inside(i + 3)), bar(11, 103, 105, 100, 105)];
  const full = makeView([...bars, { ...bars[11], time: '10:35', high: 108 }]);
  assert.equal(full.bars.length, 13);
  assert.equal(full.breakouts.upperWick.cross, null);
  assert.deepEqual(full.tenThirty, { value: 105, position: '触及上沿' });
  const complete = makeView([...fullBars, { ...fullBars.at(-1), time: '11:05' }]);
  assert.equal(complete.bars.length, 18);
  assert.deepEqual(complete.phases.map(p => [p.phase, p.cutoff, p.period, p.bars.length, p.cutoffPrice]),
    [['initial', '09:45', 5, 3, 103], ['confirm', '10:00', 10, 3, 106], ['final', '11:00', 30, 3, 118]]);
  assert.deepEqual(makeView(fullBars.slice(0, 3)).phases.map(p => p.reason), ['', '连续五分钟线 3/6 · 三根10分钟线待补', '连续五分钟线 3/18 · 三根30分钟线待补']);
  assert.match(buildIndexView({ days: [{ ...sampleDay, previousClose: null, bars: fullBars }] }, latest).phases[2].reason, /昨收待补/);
});

test('places the first bar open at 09:30 and closes at the API’s genuine end times', async () => {
  const { chartModel, buildIndexView } = await import(moduleUrl);
  const model = chartModel(buildIndexView(payload.indices[0], latest));
  assert.equal(model.points[0].minute, 0);
  assert.equal(model.points[0].value, 101);
  assert.equal(model.baseline.value, 100);
  assert.notEqual(model.points[0].y, model.baseline.y);
  assert.equal(model.points.at(-1).minute, 15);
  assert.equal(model.points.at(-1).value, 103);
  assert.ok(model.points.at(-1).x < model.endX);
  assert.equal(model.points.at(-1).x, 104);
  assert.equal(model.endX, 594);
  assert.equal(chartModel(buildIndexView({days:[{...sampleDay,bars:fullBars}]},latest)).points.at(-1).minute, 90);
});

test('15:00 evidence is independent of the opening window and needs yesterday’s close for change', async () => {
  const { buildIndexView } = await import(moduleUrl);
  const index = payload.indices[0];
  assert.equal(buildIndexView(index, latest).close, null);
  assert.equal(buildIndexView(index, older).close.change, -2.875);
  assert.deepEqual(buildIndexView({ days: [{ ...oldDay, previousClose: null }] }, older).close,
    { value: 97.125, change: null, changePct: null });
});

// The DOM double doesn't interpret markup: API text must arrive as text nodes.
function fakeNode() {
  return {
    children: [], dataset: {}, attributes: {}, handlers: {}, textContent: '', value: '', disabled: false,
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    setAttribute(key, value) { this.attributes[key] = value; },
    addEventListener(type, listener) { this.handlers[type] = listener; },
  };
}
const words = (node) => [node.textContent, ...node.children.map(words)].join(' ');

function openingDom() {
  const doc = { createElement: fakeNode, createElementNS: fakeNode };
  const nodes = Object.fromEntries(['date', 'cards', 'status', 'refresh', 'source'].map((name) => [name, fakeNode()]));
  const root = { ownerDocument: doc, querySelector(selector) { return nodes[selector.match(/data-opening-(\w+)/)?.[1]]; } };
  return { root, nodes };
}

test('renders three independent phase shapes, cutoff prices and pending reasons on a 90-minute chart', async () => {
  const { createOpeningApp } = await import(moduleUrl);
  const { root, nodes } = openingDom();
  let bars = fullBars;
  const app = createOpeningApp(root, async () => Response.json({ ...payload, indices: [{ ...payload.indices[0], days: [{ ...sampleDay, bars }] }] }));
  await app.refresh();
  const text = words(nodes.cards.children[0]);
  for (const expected of [/09:45 初判.*5分钟 × 3.*三高盘/, /10:00 确认.*10分钟 × 3.*三高盘/, /11:00 终判.*30分钟 × 3.*三高盘/, /截点价 103/, /截点价 106/, /截点价 118/, /10:30.*辅助观察/, /11:00 截点/]) assert.match(text, expected);
  assert.doesNotMatch(text, /修正版|无完整确认/);
  const flatten = node => [node, ...node.children.flatMap(flatten)];
  const axis = flatten(nodes.cards).find(node => node.className === 'opening-axis');
  assert.deepEqual(axis.children.map(node => node.textContent), ['09:30', '09:45', '10:00', '11:00']);
  bars = fullBars.slice(0, 3);
  await app.refresh();
  assert.match(words(nodes.cards), /10:00 确认.*待补.*3\/6/);
  assert.match(words(nodes.cards), /11:00 终判.*待补.*3\/18/);
});

test('counts only observed indices per date and retains gap dates as selectable placeholders', async () => {
  const { createOpeningApp } = await import(moduleUrl);
  const { root, nodes } = openingDom();
  const gap = '2026-11-25';
  const placeholder = { date: gap, previousClose: null, bars: [], close: null };
  const app = createOpeningApp(root, async () => Response.json({ ...payload, indices: [
    { ...payload.indices[0], days: [placeholder, { ...oldDay, previousClose: null, bars: [] }, sampleDay] },
    { ...payload.indices[1], days: [placeholder, { ...oldDay, close: null, bars: opening.slice(0, 1) },
      { ...sampleDay, bars: [inside(1)], close: null }] },
  ] }));
  await app.refresh();
  const statuses = () => nodes.cards.children.map(({ dataset }) => dataset.status);
  assert.deepEqual(statuses(), ['AVAILABLE', 'UNAVAILABLE']);
  assert.match(nodes.status.textContent, /1\/2 个指数有数据/);
  nodes.date.value = older;
  nodes.date.handlers.change();
  assert.deepEqual(statuses(), ['AVAILABLE', 'AVAILABLE']);
  assert.match(nodes.status.textContent, /2\/2 个指数有数据/);
  assert.match(words(nodes.cards.children[0]), /97\.125.*涨跌待定/);
  assert.match(words(nodes.cards.children[1]), /连续五分钟线 1\/3/);
  assert.deepEqual(nodes.date.children.map(({ value }) => value), [latest, older, gap]);
  nodes.date.value = gap;
  nodes.date.handlers.change();
  assert.deepEqual(statuses(), ['UNAVAILABLE', 'UNAVAILABLE']);
  assert.match(nodes.status.textContent, /0\/2 个指数有数据/);
});

test('a short index keeps an unavailable card on dates retained by its peer', async () => {
  const { createOpeningApp } = await import(moduleUrl);
  const { root, nodes } = openingDom();
  const app = createOpeningApp(root, async () => Response.json({ ...payload, indices: [
    { ...payload.indices[0], days: [sampleDay] },
    { ...payload.indices[1], days: [oldDay, sampleDay] },
  ] }));
  await app.refresh();
  nodes.date.value = older;
  nodes.date.handlers.change();
  assert.deepEqual(nodes.cards.children.map(({ dataset }) => dataset.status), ['UNAVAILABLE', 'AVAILABLE']);
  assert.match(nodes.status.textContent, /1\/2 个指数有数据/);
});

test('an all-placeholder refresh clears prior observations even in a 200 envelope', async () => {
  const { createOpeningApp } = await import(moduleUrl);
  const { root, nodes } = openingDom();
  let next = payload;
  const app = createOpeningApp(root, async () => Response.json(next));
  await app.refresh();
  assert.match(words(nodes.cards), /三高盘/);
  next = { ...payload, indices: payload.indices.map((index) => ({ ...index,
    days: [{ ...sampleDay, bars: [], close: null }],
  })) };
  await app.refresh();
  assert.match(nodes.status.textContent, /刷新失败/);
  assert.equal(nodes.date.disabled, true);
  assert.deepEqual(nodes.date.children.map(({ textContent }) => textContent), ['日期暂不可用']);
  assert.ok(nodes.cards.children.every(({ dataset }) => dataset.status === 'UNAVAILABLE'));
  assert.doesNotMatch(words(nodes.cards), /三高盘|昨收基准/);
});

test('one date controls both cards, with exact-date matching and no stale results on a failed refresh', async () => {
  const { createOpeningApp } = await import(moduleUrl);
  const { root, nodes } = openingDom();
  const requests = [];
  let settle;
  const app = createOpeningApp(root, (url, options) => {
    requests.push([url, options]);
    return new Promise((resolve) => { settle = resolve; });
  });
  const initial = app.refresh();
  assert.equal(requests.length, 1);
  assert.equal(requests[0][0], '/api/public/v1/a-index-opening');
  settle(Response.json({ ...payload, source: '<b>腾讯行情</b>' }));
  await initial;
  assert.equal(nodes.source.textContent, '<b>腾讯行情</b>');
  assert.equal(nodes.date.value, latest);
  assert.deepEqual(nodes.date.children.map(({ value }) => value), [latest, older]);
  assert.match(words(nodes.cards.children[0]), /三高盘/);
  assert.match(words(nodes.cards.children[1]), /UNAVAILABLE/);
  assert.doesNotMatch(words(nodes.cards.children[1]), /97\.125/);
  const partial = app.refresh();
  nodes.date.value = older;
  nodes.date.handlers.change();
  assert.ok(nodes.cards.children.every((card) => words(card).includes('97.125')));
  assert.match(nodes.status.textContent, /正在刷新.*2026-11-26.*上次/);
  assert.equal(app.refresh(), partial);
  assert.equal(requests.length, 2);
  settle(Response.json({ ...payload, indices: [payload.indices[0], { ...payload.indices[1], days: [] }] }));
  await partial;
  assert.equal(nodes.date.value, older);
  assert.match(words(nodes.cards.children[1]), /UNAVAILABLE/);
  assert.doesNotMatch(words(nodes.cards.children[1]), /97\.125/);

  const failed = app.refresh();
  settle(new Response(null, { status: 502 }));
  await failed;
  assert.match(nodes.status.textContent, /刷新失败/);
  assert.equal(nodes.date.disabled, true);
  assert.ok(nodes.cards.children.every((card) => words(card).includes('UNAVAILABLE')));
  assert.doesNotMatch(words(nodes.cards), /97\.125|三高盘/);

  const recover = app.refresh();
  settle(Response.json(payload));
  await recover;
  assert.equal(nodes.date.value, older);
  assert.equal(nodes.date.disabled, false);
  assert.doesNotMatch(nodes.status.textContent, /刷新失败/);
  assert.ok(nodes.cards.children.every((card) => words(card).includes('97.125')));

  nodes.date.value = latest;
  nodes.date.handlers.change();
  const nextDate = '2026-11-30';
  const next = app.refresh();
  settle(Response.json({ ...payload, indices: [
    { ...payload.indices[0], days: [...payload.indices[0].days, { ...sampleDay, date: nextDate }] },
    payload.indices[1],
  ] }));
  await next;
  assert.equal(nodes.date.value, nextDate);
  assert.match(words(nodes.cards.children[1]), /UNAVAILABLE/);
});

test('uses the shared shell with a primary ledger date and a separate folded chart date', async () => {
  const [page, subnav] = await Promise.all([readFile(pageUrl, 'utf8'), readFile(subnavUrl, 'utf8')]);
  for (const pattern of [/<BaseHead\b/, /<Header\s*\/>/, /<Footer\s*\/>/, /<main[^>]+site-shell/, /<AStockSubnav active="opening"\s*\/>/, /<label for="opening-date">/, /<button[^>]+data-opening-refresh/, /<script>\s*import.*a-index-opening\.js/, /供应商快照回看/]) {
    assert.match(page, pattern);
  }
  assert.equal((page.match(/<select\b/g) || []).length, 2);
  assert.match(page, /<details class="opening-method card">\s*<summary>分时图与突破观察<\/summary>[\s\S]*?<select[^>]+data-opening-date/);
  const links = Array.from(subnav.matchAll(/href: '([^']+)'/g), (match) => match[1]);
  assert.deepEqual(links, ['/a-compass/', '/a-compass/opening/', '/a-compass/weekly/', '/a-momentum/', '/a-macro/', '/blog/']);
});
