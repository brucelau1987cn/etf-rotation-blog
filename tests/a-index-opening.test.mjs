import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';

const route = 'https://etf.example/api/public/v1/a-index-opening';
const tencent = 'https://ifzq.gtimg.cn/appstock/app/kline';
const symbols = ['sh000001', 'sh000852'];
const names = ['上证指数', '中证1000'];
const previous = '2026-11-26';
const friday = '2026-11-27';
const monday = '2026-11-30';
const times = ['09:35', '09:40', '09:45', '09:50', '09:55', '10:00', '10:05', '10:10',
  '10:15', '10:20', '10:25', '10:30', '10:35', '10:40', '10:45', '10:50', '10:55',
  '11:00', '11:05', '11:10', '11:15', '11:20', '11:25', '11:30', '13:05', '13:10',
  '13:15', '13:20', '13:25', '13:30', '13:35', '13:40', '13:45', '13:50', '13:55',
  '14:00', '14:05', '14:10', '14:15', '14:20', '14:25', '14:30', '14:35', '14:40',
  '14:45', '14:50', '14:55', '15:00'];

function compact(date) {
  return date.replaceAll('-', '');
}

function minuteRows(date, price, count = 48) {
  return times.slice(0, count).map((time) => [compact(date) + time.replace(':', ''),
    String(price - 1), String(price), String(price + 1), String(price - 2), '5059743.00', {}, '1.0398']);
}

function dayRow(date, price) {
  // Daily open intentionally differs from the opening of the first five-minute bucket.
  return [date, String(price - 3), price.toFixed(3), String(price + 2), String(price - 4), '496533033.000'];
}

function quote(symbol, stamp, price, prev) {
  const fields = Array(31).fill('');
  [fields[0], fields[1], fields[2], fields[3], fields[4], fields[30]] =
    ['1', names[symbols.indexOf(symbol)], symbol.slice(2), String(price), String(prev), stamp];
  return fields;
}

function fixture() {
  return Object.fromEntries(symbols.map((symbol, i) => {
    const price = 3606.125 + 1000 * i;
    const qt = { [symbol]: quote(symbol, '20261127161427', price, price - 10), market: ['metadata'], zjlx: {} };
    const wrap = (rows) => ({ code: 0, msg: '', data: { [symbol]: rows } });
    return [symbol, {
      price,
      mkline: wrap({ qt, m5: minuteRows(friday, price), prec: '2' }),
      kline: wrap({ qt: structuredClone(qt), day: [dayRow(previous, price - 10), dayRow(friday, price)] }),
    }];
  }));
}

async function invoke(t, feeds, { now = '2026-11-29T10:00:00+08:00', url = route, transport, method = 'GET', waitUntil, env } = {}) {
  const api = await import('../functions/api/public/v1/a-index-opening.js');
  t.mock.method(Date, 'now', () => Date.parse(now));
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    const actual = String(url);
    requests.push([actual, options]);
    const matches = Object.entries(feeds).flatMap(([symbol, entry]) => [
      [`${tencent}/mkline?param=${symbol},m5,,320`, entry.mkline],
      [`${tencent}/kline?param=${symbol},day,,,12`, entry.kline],
    ]);
    const pair = matches.find(([expected]) => expected === actual);
    assert.ok(pair, `unexpected request ${actual}`);
    if (transport) return transport(actual, options, pair[1], requests);
    return Response.json(pair[1]);
  });
  const context = { request: new Request(url, { method }), waitUntil, env };
  const response = await (method === 'GET' ? api.onRequestGet(context) : api.onRequest(context));
  return { response, body: await response.json(), requests };
}

function empty(i) {
  return { symbol: symbols[i], name: names[i], quoteAt: null, days: [] };
}

test('fixed request returns six verified historical opening windows and session closes', async (t) => {
  const feeds = windowFixture();
  const cache = recordCache(t);
  const { response, body, requests } = await invoke(t, feeds, cache);
  assert.equal(response.status, 200);
  assert.match(response.headers.get('content-type'), /^application\/json\b/);
  assert.match(response.headers.get('cache-control'), /public, max-age=\d+, s-maxage=\d+/);
  assert.equal(cache.puts.length, 1);
  assert.deepEqual(requests.map(([url]) => url).sort(), symbols.flatMap((symbol) => [
    `${tencent}/mkline?param=${symbol},m5,,320`, `${tencent}/kline?param=${symbol},day,,,12`,
  ]).sort());
  assert.deepEqual(body, {
    source: '腾讯行情',
    indices: symbols.map((symbol, i) => ({
      symbol, name: names[i], quoteAt: '2026-11-27T16:14:27+08:00',
      days: windowDates.slice(1).map((date, j) => {
        const price = feeds[symbol].price - (5 - j) * 10;
        return { date, previousClose: price - 10, bars: times.slice(0, 18).map((time) => ({
          time, open: price - 1, high: price + 1, low: price - 2, close: price,
        })), close: price };
      }),
    })),
  });
});

test('captured Tencent package preserves both six-session windows', {
  skip: process.env.OPENING_EVIDENCE_DIR ? false : 'set OPENING_EVIDENCE_DIR to replay the captured responses',
}, async (t) => {
  const { join } = await import('node:path');
  const { createHash } = await import('node:crypto');
  const dir = process.env.OPENING_EVIDENCE_DIR;
  const manifest = JSON.parse(await readFile(join(dir, 'manifest.json'), 'utf8'));
  const captured = await Promise.all(manifest.map(async ({ symbol, kind, path, sha256 }) => {
    const bytes = await readFile(join(dir, path));
    assert.equal(createHash('sha256').update(bytes).digest('hex'), sha256);
    return { symbol, kind, body: JSON.parse(bytes) };
  }));
  const feeds = Object.fromEntries(symbols.map((symbol) => [symbol, {
    mkline: captured.find((row) => row.symbol === symbol && row.kind === 'm5').body,
    kline: captured.find((row) => row.symbol === symbol && row.kind === 'day').body,
  }]));
  const { response, body } = await invoke(t, feeds, { now: '2026-11-29T22:21:37+08:00' });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'public, max-age=10, s-maxage=30');
  // Preserve the captured v1 byte proof after the public window expands to 18.
  const legacyShape = {...body,indices:body.indices.map(index=>({...index,days:index.days.map(day=>({...day,bars:day.bars.slice(0,12)}))}))};
  assert.equal(createHash('sha256').update(JSON.stringify(legacyShape)).digest('hex'), 'f09b03636bd5b7d79574511e850ce422d5f2c497423789d77a3a2979981392a6');
});

test('lagged daily endpoint still allows the two completed Beijing morning checkpoints', async (t) => {
  const feeds = fixture();
  for (const symbol of symbols) {
    const { mkline, price } = feeds[symbol];
    mkline.data[symbol].qt[symbol] = quote(symbol, '20261130103020', price + 20, price);
    mkline.data[symbol].m5.push(...minuteRows(monday, price + 20, 13));
  }
  const { response, body } = await invoke(t, feeds, { now: '2026-11-30T02:30:21Z' });
  assert.equal(response.status, 200);
  for (const index of body.indices) {
    const { price } = feeds[index.symbol];
    assert.equal(index.quoteAt, '2026-11-30T10:30:20+08:00');
    assert.equal(index.days[0].previousClose, price - 10);
    assert.equal(index.days[0].close, price);
    assert.deepEqual(index.days.at(-1), {
      date: monday, previousClose: price, close: null,
      bars: times.slice(0, 12).map((time) => ({ time, open: price + 19, close: price + 20, high: price + 21, low: price + 18 })),
    });
  }
});

test('invalid source identity fails only its own index; two invalid pairs return 502', async (t) => {
  const feeds = fixture();
  feeds.sh000001.kline.data.sh000001.qt.sh000001[2] = '000852';
  const partial = await invoke(t, feeds);
  assert.equal(partial.response.status, 200);
  assert.equal(partial.response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(partial.body.indices[0], empty(0));
  assert.equal(partial.body.indices[1].days.at(-1).close, feeds.sh000852.price);

  feeds.sh000852.mkline.data.sh000852.qt.sh000852[0] = '51';
  const failed = await invoke(t, feeds);
  assert.equal(failed.response.status, 502);
  assert.equal(failed.response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(failed.body, { source: '腾讯行情', indices: [empty(0), empty(1)] });
});

test('bad minute slots end the reliable prefix without discarding other dates', async (t) => {
  for (const mutate of [
    (rows) => rows.splice(3, 1),
    (rows) => { rows[3][3] = '1'; },
    (rows) => { rows[3][0] = '202611270951'; },
    (rows) => { rows[3][1] = []; },
    (rows) => rows.splice(4, 0, [...rows[3]]),
    (rows) => { [rows[3], rows[4]] = [rows[4], rows[3]]; },
  ]) {
    const feeds = fixture();
    const { mkline, price } = feeds.sh000001;
    mutate(mkline.data.sh000001.m5);
    mkline.data.sh000001.m5.unshift(...minuteRows(previous, price - 10));
    const { body, response } = await invoke(t, feeds);
    const { days } = body.indices[0];
    assert.equal(days[0].close, price - 10);
    assert.deepEqual(days.at(-1).bars.map(({ time }) => time), times.slice(0, 3));
    assert.equal(days.at(-1).close, null);
    assert.equal(response.headers.get('cache-control'), 'no-store');
  }
});

test('a substituted cross-day row truncates both affected sessions at their own 09:50 slots', async (t) => {
  const feeds = fixture();
  const { mkline, price } = feeds.sh000001;
  const rows = mkline.data.sh000001.m5;
  rows[3][0] = '202611260950';
  rows.unshift(...minuteRows(previous, price - 10));
  const { body, response } = await invoke(t, feeds);
  const { days } = body.indices[0];
  assert.deepEqual(days.map(({ date, bars, close }) => [date, bars.map(({ time }) => time), close]),
    [previous, friday].map((date) => [date, times.slice(0, 3), null]));
  assert.equal(response.headers.get('cache-control'), 'no-store');
});

test('a late 09:45 conflict truncates the dated prior session and leaves an intact newer session', async (t) => {
  const feeds = fixture();
  const { mkline, price } = feeds.sh000001;
  const rows = mkline.data.sh000001.m5;
  const prior = minuteRows(previous, price - 10);
  // This 15:00 bucket is in the quarantined suffix; only the daily bar can anchor Friday.
  prior[47] = minuteRows(previous, price - 11)[47];
  rows.unshift(...prior);
  rows.push(minuteRows(previous, price - 9)[2]);
  const { body, response } = await invoke(t, feeds);
  const [affected, intact] = body.indices[0].days;
  assert.equal(affected.date, previous);
  assert.deepEqual(affected.bars.map(({ time }) => time), ['09:35', '09:40']);
  assert.equal(affected.close, null);
  assert.equal(intact.date, friday);
  assert.equal(intact.bars.length, 18);
  assert.equal(intact.previousClose, price - 10);
  assert.equal(intact.close, price);
  assert.equal(response.headers.get('cache-control'), 'no-store');
});

const earlier = '2026-11-24';
const missing = '2026-11-25';

function gapFixture({ peerHasDate = true } = {}) {
  const feeds = fixture();
  for (const symbol of symbols) {
    const { mkline, kline, price } = feeds[symbol];
    const dates = symbol === symbols[1] && peerHasDate ? [earlier, missing, previous, friday] : [earlier, previous, friday];
    const priceAt = (date) => price - (Number(friday.slice(-2)) - Number(date.slice(-2))) * 10;
    mkline.data[symbol].m5 = dates.flatMap((date) => minuteRows(date, priceAt(date)));
    kline.data[symbol].day = ['2026-11-23', ...dates].map((date) => dayRow(date, priceAt(date)));
  }
  return feeds;
}

test('a peer-observed session missing from both feeds of one index blocks its next anchor and edge cache', async (t) => {
  const feeds = gapFixture();
  const puts = [];
  const original = Object.getOwnPropertyDescriptor(globalThis, 'caches');
  Object.defineProperty(globalThis, 'caches', { configurable: true, value: { default: {
    async match() { return undefined; }, async put(...args) { puts.push(args); },
  } } });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'caches', original);
    else delete globalThis.caches;
  });
  const { response, body } = await invoke(t, feeds, { waitUntil(promise) { return promise; } });
  const [gapped, covered] = body.indices;
  const { price } = feeds.sh000001;
  assert.equal(response.status, 200);
  const affected = gapped.days.find(({ date }) => date === previous);
  assert.deepEqual(affected, {
    date: previous, previousClose: null, close: price - 10,
    bars: times.slice(0, 18).map((time) => ({ time, open: price - 11, close: price - 10, high: price - 9, low: price - 12 })),
  });
  assert.deepEqual(gapped.days.find(({ date }) => date === missing), { date: missing, previousClose: price - 30, bars: [], close: null });
  assert.equal(covered.days.find(({ date }) => date === previous).previousClose, feeds.sh000852.price - 20);
  const { buildIndexView } = await import('../src/lib/a-index-opening.js');
  assert.equal(buildIndexView(gapped, previous).pattern.label, '待补');
  assert.deepEqual(buildIndexView(gapped, previous).close, { value: price - 10, change: null, changePct: null });
  assert.deepEqual(buildIndexView(gapped, missing), { status: 'UNAVAILABLE' });
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(puts, []);
});

test('a current minute quote attests buckets without filling a missing predecessor daily bar', async (t) => {
  const feeds = fixture();
  const { mkline, kline, price } = feeds.sh000001;
  kline.data.sh000001.day.pop();
  mkline.data.sh000001.m5.push(...minuteRows(monday, price + 20, 3));
  mkline.data.sh000001.qt.sh000001 = quote(symbols[0], '20261130094500', price + 20, price);
  const { body, response } = await invoke(t, feeds, { now: '2026-11-30T09:45:10+08:00' });
  const current = body.indices[0].days.at(-1);
  assert.equal(current.date, monday);
  assert.equal(current.previousClose, null);
  assert.equal(current.bars.length, 3);
  assert.equal(current.close, null);
  assert.equal(response.headers.get('cache-control'), 'no-store');
});

test('an unobserved weekday gap without calendar coverage keeps its predecessor unresolved', async (t) => {
  const { body, response } = await invoke(t, gapFixture({ peerHasDate: false }));
  for (const index of body.indices) {
    assert.equal(index.days.some(({ date }) => date === missing), false);
    assert.equal(index.days.find(({ date }) => date === previous).previousClose, null);
  }
  assert.equal(response.headers.get('cache-control'), 'no-store');
});

test('a bound exchange calendar distinguishes a missing session from an exchange holiday', async (t) => {
  // XSHG reopened on October 8 after the 2026 National Day holiday.
  const control = fixture();
  for (const symbol of symbols) {
    const { mkline, kline, price } = control[symbol];
    kline.data[symbol].day = [dayRow('2026-09-30', price - 10), dayRow('2026-10-08', price)];
    mkline.data[symbol].m5 = minuteRows('2026-10-08', price);
    mkline.data[symbol].qt[symbol] = quote(symbol, '20261008161427', price, price - 10);
  }
  const calendar = (results) => ({ DB: { prepare(sql) {
    assert.match(sql, /SELECT\s.*\bFROM market_calendar\b/s);
    return { bind(market, start, end) {
      assert.equal(market, 'CN_A');
      assert.ok(start <= results[0].trade_date && end >= results.at(-1).trade_date);
      return { async all() { return { results }; } };
    } };
  } } });
  const closures = ['01', '02', '03', '04', '05', '06', '07'].map((date) => ({ trade_date: `2026-10-${date}`, is_open: 0 }));
  const holiday = await invoke(t, control, { now: '2026-10-08T18:00:00+08:00', env: calendar(closures) });
  assert.equal(holiday.body.indices[0].days[0].previousClose, control.sh000001.price - 10);
  assert.match(holiday.response.headers.get('cache-control'), /^public/);
  const incomplete = await invoke(t, control, { now: '2026-10-08T18:00:00+08:00', env: calendar(closures.slice(1)) });
  assert.equal(incomplete.body.indices[0].days[0].previousClose, null);
  assert.equal(incomplete.response.headers.get('cache-control'), 'no-store');
  const open = await invoke(t, gapFixture({ peerHasDate: false }), {
    env: calendar([{ trade_date: missing, is_open: 1 }]),
  });
  for (const index of open.body.indices) {
    const placeholder = index.days.find(({ date }) => date === missing);
    assert.equal(placeholder?.close, null);
    assert.deepEqual(placeholder.bars, []);
    assert.equal(index.days.find(({ date }) => date === previous).previousClose, null);
  }
  assert.equal(open.response.headers.get('cache-control'), 'no-store');
});

test('a peer missing the latest shared session cannot make a public snapshot with its older close', async (t) => {
  const feeds = fixture();
  const { mkline, price } = feeds.sh000001;
  mkline.data.sh000001.qt.sh000001 = quote(symbols[0], '20261130094500', price + 20, price);
  mkline.data.sh000001.m5.push(...minuteRows(monday, price + 20, 3));
  const { body, response } = await invoke(t, feeds, { now: '2026-11-30T09:45:10+08:00' });
  assert.equal(response.status, 200);
  assert.equal(body.indices[0].days.at(-1).bars.length, 3);
  assert.equal(body.indices[1].days.find(({ date }) => date === friday).close, feeds.sh000852.price);
  assert.equal(response.headers.get('cache-control'), 'no-store');
});

test('one observed index yields 200 when its peer has only dated anchors', async (t) => {
  const feeds = fixture();
  const { mkline, price } = feeds.sh000852;
  mkline.data.sh000852.m5 = [];
  const { body, response } = await invoke(t, feeds);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.equal(body.indices[0].days.at(-1).close, feeds.sh000001.price);
  assert.deepEqual(body.indices[1].days.at(-1), { date: friday, previousClose: price - 10, bars: [], close: null });
});

test('a historical minute prefix survives its own missing daily row without publishing a close', async (t) => {
  const feeds = fixture();
  const { mkline, kline, price } = feeds.sh000001;
  kline.data.sh000001.day.pop();
  mkline.data.sh000001.m5 = minuteRows(friday, price, 2);
  feeds.sh000852.mkline.data.sh000852.m5 = [];
  const { body, response } = await invoke(t, feeds);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(body.indices[0].days.at(-1), {
    date: friday, previousClose: price - 10, close: null,
    bars: times.slice(0, 2).map((time) => ({ time, open: price - 1, close: price, high: price + 1, low: price - 2 })),
  });
});

test('only placeholders and previous-close anchors across both indices yield 502', async (t) => {
  const feeds = fixture();
  for (const symbol of symbols) feeds[symbol].mkline.data[symbol].m5 = [];
  const { body, response } = await invoke(t, feeds);
  assert.equal(response.status, 502);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  for (const index of body.indices) {
    assert.equal(index.quoteAt, null);
    assert.deepEqual(index.days.at(-1), {
      date: friday, previousClose: feeds[index.symbol].price - 10, bars: [], close: null,
    });
  }
});

test('daily coverage retains middle and latest placeholders and an invalid predecessor breaks the anchor', async (t) => {
  const feeds = fixture();
  const { mkline, kline, price } = feeds.sh000001;
  const earlier = '2026-11-24';
  const missing = '2026-11-25';
  mkline.data.sh000001.m5 = [...minuteRows(earlier, price - 30), ...minuteRows(previous, price - 10)];
  kline.data.sh000001.day.unshift(dayRow(earlier, price - 30), dayRow(missing, price - 20));
  kline.data.sh000001.day.splice(2, 0, dayRow(missing, price - 21));
  const { body } = await invoke(t, feeds);
  const { days, quoteAt } = body.indices[0];
  assert.deepEqual(days.map(({ date }) => date), [earlier, missing, previous, friday]);
  assert.deepEqual(days[1], { date: missing, previousClose: price - 30, bars: [], close: null });
  assert.equal(days[2].previousClose, null);
  assert.deepEqual(days[3], { date: friday, previousClose: price - 10, bars: [], close: null });
  assert.equal(quoteAt, null);
});

test('intraday daily row and future buckets cannot become completed observations', async (t) => {
  const feeds = fixture();
  const { mkline, kline, price } = feeds.sh000001;
  mkline.data.sh000001.qt.sh000001 = quote(symbols[0], '20261130094459', price + 15, price);
  mkline.data.sh000001.m5.push(...minuteRows(monday, price + 15));
  kline.data.sh000001.qt.sh000001 = quote(symbols[0], '20261130094458', price + 14, price);
  kline.data.sh000001.day.push(dayRow(monday, price + 15));
  const { body } = await invoke(t, feeds, { now: '2026-11-30T09:44:59+08:00' });
  const index = body.indices[0];
  assert.equal(index.quoteAt, '2026-11-30T09:44:59+08:00');
  assert.equal(index.days.at(-1).previousClose, price);
  assert.deepEqual(index.days.at(-1).bars.map(({ time }) => time), times.slice(0, 2));
  assert.equal(index.days.at(-1).close, null);
});

test('latest quote cannot precede its session or come from the future', async (t) => {
  for (const stamp of ['20261130094502', '20261126161427', '20261127240000', '20261131100000']) {
    const feeds = fixture();
    feeds.sh000001.mkline.data.sh000001.qt.sh000001[30] = stamp;
    const { body, response } = await invoke(t, feeds, { now: '2026-11-30T09:45:01+08:00' });
    assert.equal(body.indices[0].quoteAt, null);
    assert.equal(body.indices[0].days.at(-1).date, friday);
    assert.equal(body.indices[0].days.at(-1).previousClose, feeds.sh000001.price - 10);
    assert.equal(body.indices[0].days.at(-1).close, null);
    assert.equal(response.headers.get('cache-control'), 'no-store');
  }
});

test('final close requires 48 exact slots plus matching daily and latest quote prices', async (t) => {
  for (const variant of ['valid', 'day mismatch', 'quote mismatch', 'quote before close', 'after opening gap']) {
    const feeds = fixture();
    const { mkline, kline, price } = feeds.sh000001;
    mkline.data.sh000001.qt.sh000001 = quote(symbols[0], variant === 'quote before close' ? '20261130145959' : '20261130150000',
      variant === 'quote mismatch' ? price + 20.001 : price + 20, price);
    mkline.data.sh000001.m5.push(...minuteRows(monday, price + 20));
    if (variant === 'after opening gap') mkline.data.sh000001.m5.splice(48 + 28, 1);
    kline.data.sh000001.qt.sh000001 = quote(symbols[0], '20261130150000', price + 20, price);
    kline.data.sh000001.day.push(dayRow(monday, variant === 'day mismatch' ? price + 20.001 : price + 20));
    const { body } = await invoke(t, feeds, { now: '2026-11-30T15:00:00+08:00' });
    const index = body.indices[0];
    assert.equal(index.days.at(-1).bars.length, 18);
    assert.equal(index.days.at(-1).close, variant === 'valid' ? price + 20 : null);
    assert.equal(index.quoteAt, variant === 'valid' ? '2026-11-30T15:00:00+08:00' : null);
  }
});

test('a cross-day quote cannot anchor a minute-only current date', async (t) => {
  const feeds = fixture();
  const { mkline, price } = feeds.sh000001;
  mkline.data.sh000001.m5.push(...minuteRows(monday, price + 10, 3));
  const { body } = await invoke(t, feeds, { now: '2026-11-30T09:45:00+08:00' });
  const index = body.indices[0];
  assert.equal(index.quoteAt, null);
  assert.equal(index.days.at(-1).date, friday);
});

test('query arguments and non-GET methods trigger no upstream requests', async (t) => {
  const feeds = fixture();
  const query = await invoke(t, feeds, { url: `${route}?symbol=sz000001&url=https://example.net` });
  assert.equal(query.response.status, 400);
  assert.equal(query.response.headers.get('cache-control'), 'no-store');
  assert.equal(query.requests.length, 0);
  const post = await invoke(t, feeds, { method: 'POST' });
  assert.equal(post.response.status, 405);
  assert.equal(post.response.headers.get('allow'), 'GET');
  assert.equal(post.requests.length, 0);
});

test('all four fixed requests start in parallel and a stuck body hits its hard deadline', { timeout: 7000 }, async (t) => {
  const feeds = fixture();
  const deadlines = [];
  let release;
  const slowBody = new Promise((resolve) => { release = resolve; });
  const start = performance.now();
  const { response, body, requests } = await invoke(t, feeds, {
    transport(url, options, payload, started) {
      if (started.length === 4) release();
      if (url.includes('sh000852,m5')) {
        options.signal.addEventListener('abort', () => deadlines.push(started.length), { once: true });
        return { ok: true, async json() { await slowBody; return new Promise(() => {}); },
          body: new ReadableStream({ async start() { await slowBody; } }) };
      }
      return slowBody.then(() => Response.json(payload));
    },
  });
  assert.deepEqual(deadlines, [4]);
  assert.ok(performance.now() - start < 6000);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(body.indices[1], empty(1));
  for (const [, options] of requests) {
    assert.equal(options.method, 'GET');
    assert.equal(options.redirect, 'manual');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.cache, 'no-store');
    assert.equal(new Headers(options.headers).has('cookie'), false);
    assert.equal(new Headers(options.headers).has('authorization'), false);
  }
});

test('edge cache holds only a complete public response', async (t) => {
  const cache = new Map();
  const pending = [];
  const original = Object.getOwnPropertyDescriptor(globalThis, 'caches');
  Object.defineProperty(globalThis, 'caches', { configurable: true, value: { default: {
    async match(key) { return cache.get(key.url)?.clone(); },
    async put(key, response) { cache.set(key.url, response); },
  } } });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'caches', original);
    else delete globalThis.caches;
  });
  const waitUntil = (promise) => pending.push(promise);
  const broken = fixture();
  broken.sh000852.kline.code = 1;
  const legacy = Response.json({ source: '腾讯行情', indices: [] }, { headers: { 'cache-control': 'public, max-age=10, s-maxage=30' } });
  cache.set(route, legacy);
  const afterUpgrade = await invoke(t, broken, { waitUntil });
  assert.equal(afterUpgrade.requests.length, 4);
  assert.equal(afterUpgrade.response.headers.get('cache-control'), 'no-store');
  cache.delete(route);
  const partial = await invoke(t, broken, { waitUntil });
  await Promise.all(pending.splice(0));
  assert.deepEqual(partial.body.indices[1], empty(1));
  assert.equal(cache.size, 0);
  const complete = await invoke(t, fixture(), { waitUntil });
  await Promise.all(pending.splice(0));
  assert.equal(cache.size, 1);
  const hit = await invoke(t, broken, { waitUntil });
  assert.equal(hit.requests.length, 0);
  assert.deepEqual(hit.body, complete.body);
});

test('oversized upstream bodies are cancelled without affecting the other index', async (t) => {
  let cancelled = false;
  const { body, response } = await invoke(t, fixture(), {
    transport(url, options, payload) {
      if (!url.includes('sh000001,m5')) return Response.json(payload);
      return new Response(new ReadableStream({
        start(controller) { controller.enqueue(new Uint8Array(256 * 1024)); },
        cancel() { cancelled = true; },
      }));
    },
  });
  assert.equal(cancelled, true);
  assert.deepEqual(body.indices[0], empty(0));
  assert.equal(body.indices[1].days.length, 1);
  assert.equal(response.headers.get('cache-control'), 'no-store');
});

test('a live bucket cannot end after its own minute snapshot, even if wall time has passed', async (t) => {
  const feeds = fixture();
  const { mkline, price } = feeds.sh000001;
  mkline.data.sh000001.qt.sh000001 = quote(symbols[0], '20261130094459', price + 10, price);
  mkline.data.sh000001.m5.push(...minuteRows(monday, price + 10, 3));
  const { body, response } = await invoke(t, feeds, { now: '2026-11-30T09:45:15+08:00' });
  assert.deepEqual(body.indices[0].days.at(-1).bars.map(({ time }) => time), ['09:35', '09:40']);
  assert.equal(response.headers.get('cache-control'), 'no-store');
});

test('a stale latest quote cannot invalidate a separately reconciled historical close', async (t) => {
  const feeds = fixture();
  const { mkline, kline, price } = feeds.sh000001;
  mkline.data.sh000001.m5.unshift(...minuteRows(previous, price - 10));
  mkline.data.sh000001.qt.sh000001 = quote(symbols[0], '20261126115500', price - 11, price - 20);
  kline.data.sh000001.day.unshift(dayRow('2026-11-25', price - 20));
  const { body } = await invoke(t, feeds);
  assert.equal(body.indices[0].quoteAt, null);
  assert.equal(body.indices[0].days[0].close, price - 10);
  assert.equal(body.indices[0].days[1].close, null);
});

test('a predecessor with conflicting full-session close cannot anchor the next day', async (t) => {
  const feeds = fixture();
  const { mkline, price } = feeds.sh000001;
  mkline.data.sh000001.m5.unshift(...minuteRows(previous, price - 11));
  const { body } = await invoke(t, feeds);
  assert.equal(body.indices[0].days[0].close, null);
  assert.equal(body.indices[0].days[1].previousClose, null);
});

test('a cross-day minute snapshot cannot attest current buckets even with a same-day daily row', async (t) => {
  const feeds = fixture();
  const { mkline, kline, price } = feeds.sh000001;
  mkline.data.sh000001.m5.push(...minuteRows(monday, price + 10, 3));
  kline.data.sh000001.day.push(dayRow(monday, price + 10));
  kline.data.sh000001.qt.sh000001 = quote(symbols[0], '20261130094500', price + 10, price);
  const { body, response } = await invoke(t, feeds, { now: '2026-11-30T09:45:01+08:00' });
  assert.equal(body.indices[0].quoteAt, null);
  assert.deepEqual(body.indices[0].days.at(-1), { date: monday, previousClose: price, bars: [], close: null });
  assert.equal(response.headers.get('cache-control'), 'no-store');
});

const windowDates = ['2026-11-19', '2026-11-20', '2026-11-23', '2026-11-24', '2026-11-25', previous, friday];

function windowFixture() {
  const feeds = fixture();
  for (const symbol of symbols) {
    const { mkline, kline, price } = feeds[symbol];
    const priceAt = (i) => price - (6 - i) * 10;
    mkline.data[symbol].m5 = windowDates.flatMap((date, i) => minuteRows(date, priceAt(i))).slice(-320);
    kline.data[symbol].day = windowDates.map((date, i) => dayRow(date, priceAt(i)));
  }
  return feeds;
}

function recordCache(t) {
  const puts = [];
  const entries = new Map();
  const original = Object.getOwnPropertyDescriptor(globalThis, 'caches');
  Object.defineProperty(globalThis, 'caches', { configurable: true, value: { default: {
    async match(key) { return entries.get(key.url)?.clone(); },
    async put(key, response) { puts.push(key.url); entries.set(key.url, response); },
  } } });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'caches', original);
    else delete globalThis.caches;
  });
  return { puts, waitUntil(promise) { return promise; } };
}

test('a 320-row left-cut tail can disprove its daily close without granting a session close', async (t) => {
  const feeds = windowFixture();
  const { mkline, price } = feeds.sh000001;
  const rows = mkline.data.sh000001.m5;
  assert.equal(rows[0][0], '202611191055');
  rows[31] = minuteRows(windowDates[0], price - 61).at(-1);
  const cache = recordCache(t);
  const { body, response } = await invoke(t, feeds, cache);
  const index = body.indices[0];
  assert.equal(response.status, 200);
  assert.equal(index.days[0].date, windowDates[1]);
  assert.equal(index.days[0].previousClose, null);
  assert.deepEqual(index.days[0].bars.map(({ time }) => time), times.slice(0, 18));
  assert.equal(index.days[0].close, price - 50);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(cache.puts, []);
});

test('an early Monday 09:45 duplicate truncates Monday alone and preserves Thursday and Friday', async (t) => {
  const feeds = fixture();
  const { mkline, kline, price } = feeds.sh000001;
  const rows = mkline.data.sh000001.m5;
  rows.unshift(...minuteRows(previous, price - 10));
  rows.splice(3, 0, minuteRows(monday, price + 21)[2]);
  rows.push(...minuteRows(monday, price + 20));
  mkline.data.sh000001.qt.sh000001 = quote(symbols[0], '20261130161427', price + 20, price);
  kline.data.sh000001.day.unshift(dayRow(missing, price - 20));
  kline.data.sh000001.day.push(dayRow(monday, price + 20));
  const { body, response } = await invoke(t, feeds, { now: '2026-11-30T18:00:00+08:00' });
  assert.deepEqual(body.indices[0].days.map(({ date, bars, close }) => [date, bars.map(({ time }) => time), close]), [
    [previous, times.slice(0, 18), price - 10], [friday, times.slice(0, 18), price],
    [monday, times.slice(0, 2), null],
  ]);
  assert.equal(body.indices[0].quoteAt, null);
  assert.equal(response.headers.get('cache-control'), 'no-store');
});

test('a hung calendar shares the four-second upstream budget and leaves gap anchors unresolved', { timeout: 6000 }, async (t) => {
  const cache = recordCache(t);
  const requestsFinished = [];
  const never = new Promise(() => {});
  let queries = 0;
  const env = { DB: { prepare() {
    return { bind() { return this; }, all() { queries++; return never; } };
  } } };
  let watchdog;
  const start = performance.now();
  try {
    const { response, body } = await Promise.race([
      invoke(t, gapFixture({ peerHasDate: false }), { ...cache, env, async transport(url, options, payload) {
        await new Promise((resolve) => setTimeout(resolve, 800));
        requestsFinished.push(url);
        return Response.json(payload);
      } }),
      new Promise((_, reject) => {
        watchdog = setTimeout(() => reject(new Error('D1 blocked the API beyond the upstream response budget')), 4250);
      }),
    ]);
    assert.ok(performance.now() - start < 4250);
    assert.equal(requestsFinished.length, 4);
    assert.equal(queries, 1);
    assert.equal(response.status, 200);
    for (const { days } of body.indices) {
      assert.equal(days.some(({ date }) => date === missing), false);
      assert.equal(days.find(({ date }) => date === previous).previousClose, null);
    }
    assert.equal(response.headers.get('cache-control'), 'no-store');
    assert.deepEqual(cache.puts, []);
  } finally {
    clearTimeout(watchdog);
  }
});

for (const [label, isOpen, expectedDates, directive] of [
  ['open', 1, [friday, monday], 'no-store'],
  ['closed', 0, [friday], 'public, max-age=10, s-maxage=30'],
  ['unknown', null, [friday], 'no-store'],
]) {
  test(`a Beijing weekday after stale feeds handles tail calendar state: ${label}`, async (t) => {
    const cache = recordCache(t);
    const bindings = [];
    const env = { DB: { prepare() {
      return { bind(...args) { bindings.push(args); return this; }, async all() {
        return { results: isOpen === null ? [] : [{ trade_date: monday, is_open: isOpen }] };
      } };
    } } };
    const { body, response } = await invoke(t, fixture(), { ...cache, env, now: '2026-11-30T15:30:00+08:00' });
    assert.equal(response.status, 200);
    for (const { days } of body.indices) {
      assert.deepEqual(days.map(({ date }) => date), expectedDates);
      const tail = days.find(({ date }) => date === monday);
      if (isOpen === 1) {
        assert.deepEqual(tail.bars, []);
        assert.equal(tail.close, null);
      }
    }
    assert.equal(response.headers.get('cache-control'), directive);
    assert.deepEqual(bindings, [['CN_A', previous, monday]]);
    assert.equal(cache.puts.length, isOpen === 0 ? 1 : 0);
  });
}

test('a cache entry for the previous Beijing date cannot bypass tail reconciliation', async (t) => {
  const cache = recordCache(t);
  const feeds = fixture();
  const sunday = await invoke(t, feeds, { ...cache, now: '2026-11-29T15:59:59Z' });
  assert.match(sunday.response.headers.get('cache-control'), /^public/);
  const result = await invoke(t, feeds, { ...cache, now: '2026-11-29T16:00:00Z' });
  assert.equal(result.requests.length, 4);
  assert.equal(result.response.headers.get('cache-control'), 'no-store');
  assert.equal(cache.puts.length, 1);
});

test('edge completeness checks the full shared review window when one index has only Friday minutes', async (t) => {
  const feeds = windowFixture();
  feeds.sh000001.mkline.data.sh000001.m5 = minuteRows(friday, feeds.sh000001.price);
  const cache = recordCache(t);
  const { body, response } = await invoke(t, feeds, cache);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(cache.puts, []);
  const [short, full] = body.indices;
  assert.equal(short.days.at(-1).close, feeds.sh000001.price);
  assert.deepEqual(full.days.map(({ date }) => date), windowDates.slice(1));
  const { buildIndexView } = await import('../src/lib/a-index-opening.js');
  for (const date of windowDates.slice(1, -1)) {
    assert.deepEqual(buildIndexView(short, date), { status: 'UNAVAILABLE' });
    assert.equal(buildIndexView(full, date).status, 'AVAILABLE');
  }
});

test('identity-verified empty daily arrays preserve historical minutes without any closing prices', async (t) => {
  const feeds = fixture();
  const cache = recordCache(t);
  for (const symbol of symbols) feeds[symbol].kline.data[symbol].day = [];
  const { body, response } = await invoke(t, feeds, cache);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(cache.puts, []);
  for (const index of body.indices) {
    assert.equal(index.quoteAt, null);
    assert.equal(index.days[0].date, friday);
    assert.equal(index.days[0].previousClose, null);
    assert.equal(index.days[0].close, null);
    assert.deepEqual(index.days[0].bars.map(({ time }) => time), times.slice(0, 18));
  }
  delete feeds.sh000001.kline.data.sh000001.qt;
  const unauthenticated = await invoke(t, feeds, cache);
  assert.deepEqual(unauthenticated.body.indices[0], empty(0));
  assert.equal(unauthenticated.response.status, 200);
});

test('intraday daily query accepts 13 rows from Tencent and rejects 14 rows', async (t) => {
  const feeds = fixture();
  const priorDays = [
    '2026-11-12', '2026-11-13', '2026-11-16', '2026-11-17', '2026-11-18',
    '2026-11-19', '2026-11-20', '2026-11-23', '2026-11-24', '2026-11-25',
  ];
  for (const symbol of symbols) {
    const { mkline, kline, price } = feeds[symbol];
    kline.data[symbol].day = [
      ...priorDays.map((date) => dayRow(date, price - 20)),
      ...kline.data[symbol].day,
      dayRow(monday, price + 20),
    ];
    assert.equal(kline.data[symbol].day.length, 13);
    mkline.data[symbol].m5.push(...minuteRows(monday, price + 20, 3));
    mkline.data[symbol].qt[symbol] = quote(symbol, '20261130094510', price + 20, price);
  }
  const cache = recordCache(t);
  const { body, response } = await invoke(t, feeds, { ...cache, now: '2026-11-30T09:46:00+08:00' });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('cache-control'), 'public, max-age=10, s-maxage=30');
  for (const index of body.indices) {
    assert.equal(index.days.at(-1).date, monday);
    assert.equal(index.days.at(-1).bars.length, 3);
    assert.equal(index.days.at(-1).close, null);
  }
});

test('daily query rejects 14 rows exceeding the intraday cap', async (t) => {
  const feeds = fixture();
  const priorDays = [
    '2026-11-12', '2026-11-13', '2026-11-16', '2026-11-17', '2026-11-18',
    '2026-11-19', '2026-11-20', '2026-11-23', '2026-11-24', '2026-11-25',
  ];
  for (const symbol of symbols) {
    const { mkline, kline, price } = feeds[symbol];
    kline.data[symbol].day = [
      dayRow('2026-11-11', price - 30),
      ...priorDays.map((date) => dayRow(date, price - 20)),
      ...kline.data[symbol].day,
      dayRow(monday, price + 20),
    ];
    mkline.data[symbol].m5.push(...minuteRows(monday, price + 20, 3));
    mkline.data[symbol].qt[symbol] = quote(symbol, '20261130094510', price + 20, price);
  }
  feeds.sh000852.kline.data.sh000852.day.shift();
  assert.equal(feeds.sh000001.kline.data.sh000001.day.length, 14);
  assert.equal(feeds.sh000852.kline.data.sh000852.day.length, 13);
  const oversized = await invoke(t, feeds, { now: '2026-11-30T09:46:00+08:00' });
  assert.equal(oversized.response.status, 200);
  assert.equal(oversized.response.headers.get('cache-control'), 'no-store');
  assert.deepEqual(oversized.body.indices[0], empty(0));
  assert.equal(oversized.body.indices[1].days.at(-1).bars.length, 3);
});
