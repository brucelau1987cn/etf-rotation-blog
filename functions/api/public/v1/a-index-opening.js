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
const CACHE_VERSION = '2';
const DAY_MS = 86_400_000;
const MAX_CALENDAR_DAYS = 366;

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
  const sessions = new Map();
  let active = null;
  for (const row of rows) {
    const stamp = Array.isArray(row) ? row[0] : null;
    const date = typeof stamp === 'string' && /^\d{8}/.test(stamp) ? tradingDate(compactDate(stamp)) : null;
    if (date && date > clock.date) continue;
    if (!date) {
      if (active) active.broken = true;
      continue;
    }
    const time = /^\d{12}$/.test(stamp) ? `${stamp.slice(8, 10)}:${stamp.slice(10, 12)}` : '';
    const slot = SLOT_INDEX.get(time);
    if (date === clock.date && slot !== undefined && time > clock.time) continue;
    const session = sessions.get(date) ?? { date, firstSlot: null, bars: [], broken: false };
    sessions.set(date, session);
    if (active && date < active.date) {
      // A backdated row can invalidate an already accepted slot. The active
      // session has its own continuity check if the row replaced one of its slots.
      const keep = slot === undefined || session.firstSlot === null ? 0 : Math.max(0, slot - session.firstSlot);
      session.bars.length = Math.min(session.bars.length, keep);
      session.broken = true;
      continue;
    }
    active = session;
    if (slot === undefined) {
      session.broken = true;
      continue;
    }
    session.firstSlot ??= slot;
    const expected = session.firstSlot + session.bars.length;
    if (slot < expected) {
      session.bars.length = Math.max(0, slot - session.firstSlot);
      session.broken = true;
    }
    if (session.broken) continue;
    const values = ohlc(row);
    if (slot !== expected || !values) {
      session.broken = true;
      continue;
    }
    session.bars.push({ time, ...values });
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

function lastSlotClose(session) {
  if (!session || session.broken || session.firstSlot !== 0 || session.bars.length !== M5_SLOTS.length) return null;
  return session.bars.at(-1).close;
}

function hasUnknownGap(from, to, calendar) {
  const start = Date.parse(from), end = Date.parse(to);
  if (end - start > MAX_CALENDAR_DAYS * DAY_MS) return true;
  for (let ms = start + DAY_MS; ms < end; ms += DAY_MS) {
    const day = new Date(ms);
    // Weekends are closed. An unobserved weekday is unknown unless the
    // exchange calendar explicitly marks it closed.
    if (day.getUTCDay() % 6 !== 0 && calendar.get(day.toISOString().slice(0, 10)) !== 0) return true;
  }
  return false;
}

async function readCalendar(db, observed) {
  const calendar = new Map();
  if (!db || !observed.some((date, i) => i > 0 && hasUnknownGap(observed[i - 1], date, calendar))) return calendar;
  const to = observed.at(-1);
  const earliest = new Date(Date.parse(to) - (MAX_CALENDAR_DAYS - 1) * DAY_MS).toISOString().slice(0, 10);
  const from = observed[0] > earliest ? observed[0] : earliest;
  try {
    const { results } = await db.prepare(`SELECT trade_date, is_open FROM market_calendar
      WHERE market = ? AND trade_date BETWEEN ? AND ? ORDER BY trade_date`).bind('CN_A', from, to).all();
    for (const { trade_date: date, is_open: open } of results) {
      if (date >= from && date <= to && tradingDate(date) && (open === 0 || open === 1)) calendar.set(date, open);
    }
  } catch {
    calendar.clear();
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
  const dailyValid = dailyFields && Array.isArray(daily.day) && daily.day.length <= DAILY_LIMIT;
  const quote = minutesValid ? parseQuote(minuteFields, clock) : null;
  const sessions = minutesValid ? parseMinutes(minute.m5, clock) : new Map();
  const dailyDates = dailyValid ? parseDaily(daily.day, clock) : new Map();
  const dates = [...new Set([...dailyDates.keys(), ...sessions.keys(), ...(quote?.date === clock.date ? [quote.date] : [])])].sort();
  return { index, quote, sessions, dailyDates, dates, minuteCount: minutesValid ? minute.m5.length : 0,
    valid: minutesValid && dailyDates.size > 0 };
}

function buildIndex(parsed, dates, predecessors, clock) {
  const { index, quote, sessions, dailyDates, minuteCount, valid } = parsed;
  const entry = { ...index, quoteAt: null, days: [] };
  if (!valid) return entry;
  const latestDate = parsed.dates.at(-1);
  const firstMinute = [...sessions.keys()].sort()[0];
  const firstSession = sessions.get(firstMinute);
  // Only omit the oldest partial session when the 320-row window really cut its left edge.
  const cutAtStart = minuteCount === MINUTE_LIMIT && firstSession?.firstSlot > 0 && !firstSession.broken &&
    firstSession.firstSlot + firstSession.bars.length === M5_SLOTS.length;

  for (const date of dates) {
    if (date < (firstMinute ?? parsed.dates[0]) && date !== latestDate) continue;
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
    const priorMinuteClose = lastSlotClose(sessions.get(priorDate));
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
  const cache = globalThis.caches?.default;
  // Old entries may have accepted a date gap or a misattributed minute.
  const key = cache ? new Request(`${url.origin}${url.pathname}?snapshot=${CACHE_VERSION}`) : null;
  if (cache) {
    try {
      const hit = await cache.match(key);
      if (hit) return hit;
    } catch {
      // Edge cache availability is independent of Tencent availability.
    }
  }
  const bodies = await Promise.all(INDICES.flatMap(({ symbol }) => [
    fetchJson(`${UPSTREAM}/mkline?param=${symbol},m5,,${MINUTE_LIMIT}`),
    fetchJson(`${UPSTREAM}/kline?param=${symbol},day,,,${DAILY_LIMIT}`),
  ]));
  const clock = beijingClock(Date.now());
  const parsed = INDICES.map((index, i) => parseIndex(index, bodies[2 * i], bodies[2 * i + 1], clock));
  const observed = [...new Set(parsed.flatMap(({ dates }) => dates))].sort();
  const calendar = await readCalendar(env?.DB, observed);
  const sharedDates = [...new Set([...observed, ...[...calendar.keys()].filter((date) => calendar.get(date) === 1)])].sort();
  const predecessors = new Map(sharedDates.map((date, i) => {
    const prior = sharedDates[i - 1];
    return [date, prior && !hasUnknownGap(prior, date, calendar) ? prior : null];
  }));
  const indices = parsed.map((entry) => buildIndex(entry, sharedDates, predecessors, clock));
  const status = indices.some(({ days }) => days.some(hasEvidence)) ? 200 : 502;
  const expectedOpeningBars = M5_SLOTS.slice(0, OPENING_SLOTS).filter((slot) => slot <= clock.time).length;
  const complete = indices.every((index) => index.quoteAt?.slice(0, 10) === sharedDates.at(-1) && index.days.length && index.days.every((day) =>
    hasEvidence(day) && day.previousClose !== null && (day.date === clock.date && clock.time < SESSION_END ?
      day.bars.length === expectedOpeningBars : day.close !== null)));
  const response = json({ source: SOURCE, indices }, status, complete ? CACHE : 'no-store');
  if (complete && cache && waitUntil) waitUntil(cache.put(key, response.clone()).catch(() => {}));
  return response;
}

export function onRequest(context) {
  return context.request.method === 'GET' ? onRequestGet(context) : json({ error: '仅支持 GET' }, 405, 'no-store', { allow: 'GET' });
}
