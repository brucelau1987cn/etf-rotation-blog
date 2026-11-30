const SOURCE = '腾讯行情';
const UPSTREAM = 'https://ifzq.gtimg.cn/appstock/app/kline';
const INDICES = [
  { symbol: 'sh000001', name: '上证指数' },
  { symbol: 'sh000852', name: '中证1000' },
];
const M5_SLOTS = [
  '09:35', '09:40', '09:45', '09:50', '09:55', '10:00', '10:05', '10:10',
  '10:15', '10:20', '10:25', '10:30', '10:35', '10:40', '10:45', '10:50',
  '10:55', '11:00', '11:05', '11:10', '11:15', '11:20', '11:25', '11:30',
  '13:05', '13:10', '13:15', '13:20', '13:25', '13:30', '13:35', '13:40',
  '13:45', '13:50', '13:55', '14:00', '14:05', '14:10', '14:15', '14:20',
  '14:25', '14:30', '14:35', '14:40', '14:45', '14:50', '14:55', '15:00',
];
const SLOT_INDEX = new Map(M5_SLOTS.map((time, i) => [time, i]));
const SESSION_END = '15:00';
const OPENING_SLOTS = 12;
const MINUTE_LIMIT = 320;
const DAILY_LIMIT = 12;
const TIMEOUT_MS = 4000;
const BODY_LIMIT = 128 * 1024;
const CACHE = 'public, max-age=10, s-maxage=30';
const CACHE_VERSION = '3';
const DAY_MS = 86_400_000;
const MAX_CALENDAR_DAYS = 366;
const RESPONSE_MARGIN_MS = 100;

function tradingDate(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const date = new Date(`${value}T00:00:00Z`);
  const weekday = date.getUTCDay();
  return weekday > 0 && weekday < 6 && date.toISOString().slice(0, 10) === value ? value : null;
}

function compactDate(value) {
  return `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}`;
}

function beijingClock(now) {
  const local = new Date(now + 8 * 3600_000).toISOString();
  return { now, date: local.slice(0, 10), time: local.slice(11, 16) };
}

function price(value) {
  if (typeof value !== 'string' && typeof value !== 'number') return null;
  // Decimal index points; preserve all supplied precision and compare exactly.
  if (!/^\d+(?:\.\d{1,4})?$/.test(String(value))) return null;
  const parsed = Number(value);
  return parsed > 0 && parsed < Number.MAX_SAFE_INTEGER / 10_000 ? parsed : null;
}

function ohlc(row) {
  if (!Array.isArray(row) || row.length < 5) return null;
  const [open, close, high, low] = row.slice(1, 5).map(price);
  if ([open, close, high, low].includes(null) || high < Math.max(open, close) || low > Math.min(open, close)) return null;
  return { open, high, low, close };
}

function quoteFields(root, { symbol, name }) {
  const fields = root?.qt?.[symbol];
  // qt also has non-symbol keys such as market, zhishu and zjlx.
  return Array.isArray(fields) && fields[0] === '1' && fields[1] === name && fields[2] === symbol.slice(2) ? fields : null;
}

function parseQuote(fields, clock) {
  const raw = fields[30];
  if (typeof raw !== 'string' || !/^\d{14}$/.test(raw)) return null;
  const date = tradingDate(compactDate(raw));
  const hour = Number(raw.slice(8, 10));
  const minute = Number(raw.slice(10, 12));
  const second = Number(raw.slice(12, 14));
  const time = `${raw.slice(8, 10)}:${raw.slice(10, 12)}`;
  const seconds = raw.slice(12, 14);
  const iso = `${date}T${time}:${seconds}+08:00`;
  const latest = price(fields[3]);
  const previousClose = price(fields[4]);
  if (!date || hour > 23 || minute > 59 || second > 59 || !(Date.parse(iso) <= clock.now) ||
      latest === null || previousClose === null) return null;
  return { date, time, iso, latest, previousClose };
}

function parseDaily(rows, clock) {
  const dates = new Map();
  let highWater = '';
  for (const row of rows) {
    const date = Array.isArray(row) ? tradingDate(row[0]) : null;
    if (!date || date > clock.date) continue;
    // Keep a dated bad row as a gap so the next day cannot skip over it.
    dates.set(date, date > highWater ? ohlc(row) : null);
    if (date > highWater) highWater = date;
  }
  return dates;
}

function parseMinutes(rows, clock) {
  const buckets = new Map();
  let lastBucket;
  let latestOpening = '';
  for (const row of rows) {
    const stamp = Array.isArray(row) ? row[0] : null;
    const date = typeof stamp === 'string' && /^\d{8}/.test(stamp) ? tradingDate(compactDate(stamp)) : null;
    if (date && date > clock.date) continue;
    if (!date) {
      lastBucket?.push({});
      continue;
    }
    const time = /^\d{12}$/.test(stamp) ? `${stamp.slice(8, 10)}:${stamp.slice(10, 12)}` : '';
    const slot = SLOT_INDEX.get(time);
    if (date === clock.date && slot !== undefined && time > clock.time) continue;
    const values = slot === undefined ? null : ohlc(row);
    // A stray later bucket cannot open another session in the provider stream.
    if (slot === 0 && values && date > latestOpening) latestOpening = date;
    lastBucket = buckets.get(date) ?? [];
    lastBucket.push({ slot, time, values, late: date < latestOpening });
    buckets.set(date, lastBucket);
  }

  const sessions = new Map();
  for (const [date, bucket] of buckets) {
    const opening = bucket.findIndex(({ slot }) => slot === 0);
    const start = Math.max(0, opening);
    // Rows appearing before their own opening can only dispute their own slots.
    const earlyLimit = bucket.slice(0, start).reduce((limit, { slot }) => Math.min(limit, slot ?? 0), M5_SLOTS.length);
    const session = { firstSlot: null, bars: [], broken: start > 0 };
    for (const { slot, time, values, late } of bucket.slice(start)) {
      if (slot === undefined) {
        session.broken = true;
        break;
      }
      session.firstSlot ??= slot;
      const expected = session.firstSlot + session.bars.length;
      if (slot < expected || late) {
        session.bars.length = Math.min(session.bars.length, Math.max(0, slot - session.firstSlot));
        session.broken = true;
        break;
      }
      if (slot !== expected || !values || slot >= earlyLimit) {
        session.broken = true;
        break;
      }
      session.bars.push({ time, ...values });
    }
    // Even after a gap, a later backwards or duplicate row can dispute a retained slot.
    for (const { slot } of bucket.slice(start + session.bars.length)) {
      if (slot !== undefined && session.firstSlot !== null && slot < session.firstSlot + session.bars.length) {
        session.bars.length = Math.max(0, slot - session.firstSlot);
      }
    }
    sessions.set(date, session);
  }
  return sessions;
}

async function readJson(response, signal) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, { once: true });
  let text = '';
  let size = 0;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (signal.aborted) return null;
      if (done) return JSON.parse(text + decoder.decode());
      size += value.byteLength;
      if (size > BODY_LIMIT) return null;
      text += decoder.decode(value, { stream: true });
    }
  } finally {
    // Cancellation must not hold up either a timeout or a completed response.
    signal.removeEventListener('abort', cancel);
    cancel();
  }
}

async function fetchJson(url) {
  const controller = new AbortController();
  let timer;
  const deadline = new Promise((resolve) => {
    timer = setTimeout(() => {
      controller.abort();
      resolve(null);
    }, TIMEOUT_MS);
  });
  const read = (async () => {
    const response = await fetch(url, {
      method: 'GET', redirect: 'manual', credentials: 'omit', cache: 'no-store',
      headers: { accept: 'application/json' }, signal: controller.signal,
    });
    if (!response.ok || controller.signal.aborted) {
      void response.body?.cancel().catch(() => {});
      return null;
    }
    return readJson(response, controller.signal);
  })();
  try {
    return await Promise.race([read, deadline]);
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
    controller.abort();
  }
}

function payloadRoot(body, { symbol }) {
  if (body?.code !== 0 || !body.data || Object.keys(body.data).length !== 1) return null;
  return body.data[symbol] ?? null;
}

function tailSlotClose(session) {
  if (!session || session.broken || session.firstSlot === null ||
      session.firstSlot + session.bars.length !== M5_SLOTS.length) return null;
  return session.bars.at(-1).close;
}

function hasUnknownGap(from, to, calendar, includeEnd = false) {
  const start = Date.parse(from), end = Date.parse(to);
  if (end - start > MAX_CALENDAR_DAYS * DAY_MS) return true;
  for (let ms = start + DAY_MS; ms < end || (includeEnd && ms === end); ms += DAY_MS) {
    const day = new Date(ms);
    // Weekends are closed. An unobserved weekday is unknown unless the
    // exchange calendar explicitly marks it closed.
    if (day.getUTCDay() % 6 !== 0 && calendar.get(day.toISOString().slice(0, 10)) !== 0) return true;
  }
  return false;
}

async function readCalendar(db, observed, to, deadline) {
  const calendar = new Map();
  if (!db || !observed.length || (!hasUnknownGap(observed.at(-1), to, calendar, true) &&
      !observed.some((date, i) => i > 0 && hasUnknownGap(observed[i - 1], date, calendar)))) return calendar;
  const remaining = deadline - performance.now();
  if (remaining <= 0) return calendar;
  const earliest = new Date(Date.parse(to) - (MAX_CALENDAR_DAYS - 1) * DAY_MS).toISOString().slice(0, 10);
  const from = observed[0] > earliest ? observed[0] : earliest;
  let timer;
  try {
    const timeout = new Promise((resolve) => { timer = setTimeout(resolve, remaining, { results: [] }); });
    // CN_A is the XSHG calendar. The race also handles rejections after the timeout.
    const query = db.prepare(`SELECT trade_date, is_open FROM market_calendar
      WHERE market = ? AND trade_date BETWEEN ? AND ? ORDER BY trade_date`).bind('CN_A', from, to).all();
    const { results } = await Promise.race([query, timeout]);
    for (const { trade_date: date, is_open: open } of results) {
      if (date >= from && date <= to && tradingDate(date) && (open === 0 || open === 1)) calendar.set(date, open);
    }
  } catch {
    calendar.clear();
  } finally {
    clearTimeout(timer);
  }
  return calendar;
}

function hasEvidence(day) {
  return day.bars.length > 0 || day.close !== null;
}

function parseIndex(index, minuteBody, dailyBody, clock) {
  const minute = payloadRoot(minuteBody, index);
  const daily = payloadRoot(dailyBody, index);
  const minuteFields = quoteFields(minute, index);
  const dailyFields = quoteFields(daily, index);
  const minutesValid = minuteFields && Array.isArray(minute.m5) && minute.m5.length <= MINUTE_LIMIT;
  // Tencent's day,,,N kline endpoint returns N completed sessions plus the live intraday session.
  const dailyValid = dailyFields && Array.isArray(daily.day) && daily.day.length <= DAILY_LIMIT + 1;
  const quote = minutesValid ? parseQuote(minuteFields, clock) : null;
  const sessions = minutesValid ? parseMinutes(minute.m5, clock) : new Map();
  const dailyDates = dailyValid ? parseDaily(daily.day, clock) : new Map();
  const dates = [...new Set([...dailyDates.keys(), ...sessions.keys(), ...(quote?.date === clock.date ? [quote.date] : [])])].sort();
  return { index, quote, sessions, dailyDates, dates, minuteCount: minutesValid ? minute.m5.length : 0,
    valid: minutesValid && dailyValid && (daily.day.length === 0 || dailyDates.size > 0) };
}

function reviewWindow({ dates, sessions, minuteCount }) {
  const firstMinute = [...sessions.keys()].sort()[0];
  const firstSession = sessions.get(firstMinute);
  // Only omit the oldest partial session when the 320-row window really cut its left edge.
  const cutAtStart = minuteCount === MINUTE_LIMIT && firstSession?.firstSlot > 0 && tailSlotClose(firstSession) !== null;
  return { firstMinute, cutAtStart, start: firstMinute ?? dates[0] };
}

function buildIndex(parsed, dates, predecessors, clock, { firstMinute, cutAtStart, start }) {
  const { index, quote, sessions, dailyDates, valid } = parsed;
  const entry = { ...index, quoteAt: null, days: [] };
  if (!valid) return entry;
  const latestDate = parsed.dates.at(-1);

  for (const date of dates) {
    if (date < start && date !== latestDate) continue;
    if (date === firstMinute && cutAtStart && date !== latestDate) continue;
    const current = date === clock.date;
    const ended = !current || clock.time >= SESSION_END;
    const day = dailyDates.get(date);
    const knownDate = dailyDates.has(date);
    const latestQuote = date === latestDate && quote?.date === date ? quote : null;
    // A date from the peer or the calendar may create a placeholder, never prices.
    // A minute-only date still needs its own same-day quote when live.
    if (current && !knownDate && !latestQuote && date === latestDate) continue;
    const priorDate = predecessors.get(date);
    let previousClose = dailyDates.get(priorDate)?.close ?? null;
    const priorSession = sessions.get(priorDate);
    // A proven 15:00 tail can veto a daily anchor. Only 48 slots can publish a close.
    const priorMinuteClose = priorSession?.firstSlot === 0 || (cutAtStart && priorDate === firstMinute)
      ? tailSlotClose(priorSession) : null;
    if (priorMinuteClose !== null && previousClose !== null && priorMinuteClose !== previousClose) previousClose = null;
    if (current && latestQuote && previousClose !== latestQuote.previousClose) previousClose = null;

    const session = sessions.get(date);
    let bars = session?.firstSlot === 0 ? session.bars : [];
    if (current) bars = latestQuote ? bars.filter(({ time }) => time <= latestQuote.time) : [];
    let close = ended && !session?.broken && bars.length === M5_SLOTS.length && day?.close === bars.at(-1).close
      ? day.close : null;
    const finalQuote = latestQuote && latestQuote.time >= SESSION_END && latestQuote.latest === close;
    if (ended && date === latestDate && !finalQuote) close = null;
    if (latestQuote && previousClose !== null && latestQuote.previousClose === previousClose &&
        (!ended || finalQuote)) entry.quoteAt = latestQuote.iso;
    entry.days.push({ date, previousClose, bars: bars.slice(0, OPENING_SLOTS), close });
  }
  return entry;
}

function json(body, status, cacheControl = 'no-store', headers = {}) {
  return Response.json(body, { status, headers: { 'cache-control': cacheControl, ...headers } });
}

export async function onRequestGet({ request, env, waitUntil }) {
  const url = new URL(request.url);
  if (url.search) return json({ error: '此接口不接受查询参数' }, 400);
  const cacheDate = beijingClock(Date.now()).date;
  const cache = globalThis.caches?.default;
  // A new Beijing date needs its own tail reconciliation.
  const key = cache ? new Request(`${url.origin}${url.pathname}?snapshot=${CACHE_VERSION}&date=${cacheDate}`) : null;
  if (cache) {
    try {
      const hit = await cache.match(key);
      if (hit) return hit;
    } catch {
      // Edge cache availability is independent of Tencent availability.
    }
  }
  const deadline = performance.now() + TIMEOUT_MS - RESPONSE_MARGIN_MS;
  const bodies = await Promise.all(INDICES.flatMap(({ symbol }) => [
    fetchJson(`${UPSTREAM}/mkline?param=${symbol},m5,,${MINUTE_LIMIT}`),
    fetchJson(`${UPSTREAM}/kline?param=${symbol},day,,,${DAILY_LIMIT}`),
  ]));
  const clock = beijingClock(Date.now());
  const parsed = INDICES.map((index, i) => parseIndex(index, bodies[2 * i], bodies[2 * i + 1], clock));
  const observed = [...new Set(parsed.flatMap(({ dates }) => dates))].sort();
  const calendar = await readCalendar(env?.DB, observed, clock.date, deadline);
  const sharedDates = [...new Set([...observed, ...[...calendar.keys()].filter((date) => calendar.get(date) === 1)])].sort();
  const predecessors = new Map(sharedDates.map((date, i) => {
    const prior = sharedDates[i - 1];
    return [date, prior && !hasUnknownGap(prior, date, calendar) ? prior : null];
  }));
  const windows = parsed.map(reviewWindow);
  const indices = parsed.map((entry, i) => buildIndex(entry, sharedDates, predecessors, clock, windows[i]));
  const status = indices.some(({ days }) => days.some(hasEvidence)) ? 200 : 502;
  const expectedOpeningBars = M5_SLOTS.slice(0, OPENING_SLOTS).filter((slot) => slot <= clock.time).length;
  // Derive the comparison range from shared evidence before checking either output.
  const reviewDates = sharedDates.filter((date) => windows.some(({ start, firstMinute, cutAtStart }) =>
    date >= start && !(cutAtStart && date === firstMinute)));
  const latest = sharedDates.at(-1);
  const complete = reviewDates.length > 0 && !hasUnknownGap(latest, clock.date, calendar, true) && indices.every((index) =>
    index.quoteAt?.slice(0, 10) === latest && index.days.length === reviewDates.length && index.days.every((day, i) =>
      day.date === reviewDates[i] && hasEvidence(day) && day.previousClose !== null &&
      (day.date === clock.date && clock.time < SESSION_END ? day.bars.length === expectedOpeningBars : day.close !== null)));
  const response = json({ source: SOURCE, indices }, status, complete ? CACHE : 'no-store');
  if (complete && cache && waitUntil && cacheDate === clock.date) waitUntil(cache.put(key, response.clone()).catch(() => {}));
  return response;
}

export function onRequest(context) {
  return context.request.method === 'GET' ? onRequestGet(context) : json({ error: '仅支持 GET' }, 405, 'no-store', { allow: 'GET' });
}
