import assert from 'node:assert/strict';
import test from 'node:test';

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

async function invoke(t, feeds, { now = '2026-11-29T10:00:00+08:00', url = route, transport, method = 'GET', waitUntil } = {}) {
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
  const context = { request: new Request(url, { method }), waitUntil };
  const response = await (method === 'GET' ? api.onRequestGet(context) : api.onRequest(context));
  return { response, body: await response.json(), requests };
}

function empty(i) {
  return { symbol: symbols[i], name: names[i], quoteAt: null, days: [] };
}

test('fixed request returns six verified historical opening windows and session closes', async (t) => {
  const feeds = fixture();
  const sessions = ['2026-11-19', '2026-11-20', '2026-11-23', '2026-11-24', '2026-11-25', previous, friday];
  for (const symbol of symbols) {
    const { mkline, kline, price } = feeds[symbol];
    const priceAt = (i) => price - (6 - i) * 10;
    mkline.data[symbol].m5 = sessions.flatMap((date, i) => minuteRows(date, priceAt(i))).slice(-320);
    kline.data[symbol].day = sessions.map((date, i) => dayRow(date, priceAt(i)));
  }
  const { response, body, requests } = await invoke(t, feeds);
  assert.equal(response.status, 200);
  assert.match(response.headers.get('content-type'), /^application\/json\b/);
  assert.match(response.headers.get('cache-control'), /public, max-age=\d+, s-maxage=\d+/);
  assert.deepEqual(requests.map(([url]) => url).sort(), symbols.flatMap((symbol) => [
    `${tencent}/mkline?param=${symbol},m5,,320`, `${tencent}/kline?param=${symbol},day,,,12`,
  ]).sort());
  assert.deepEqual(body, {
    source: '腾讯行情',
    indices: symbols.map((symbol, i) => ({
      symbol, name: names[i], quoteAt: '2026-11-27T16:14:27+08:00',
      days: sessions.slice(1).map((date, j) => {
        const price = feeds[symbol].price - (5 - j) * 10;
        return { date, previousClose: price - 10, bars: times.slice(0, 12).map((time) => ({
          time, open: price - 1, high: price + 1, low: price - 2, close: price,
        })), close: price };
      }),
    })),
  });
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
    (rows) => { rows[3][0] = '202611260950'; },
  ]) {
    const feeds = fixture();
    const { mkline, kline, price } = feeds.sh000001;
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
    assert.equal(index.days.at(-1).bars.length, 12);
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
