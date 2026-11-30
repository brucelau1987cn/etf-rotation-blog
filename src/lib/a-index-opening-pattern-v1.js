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
const TIMES = ['09:35', '09:40', '09:45', '09:50', '09:55', '10:00', '10:05', '10:10', '10:15', '10:20', '10:25', '10:30'];
const isPrice = (value) => Number.isFinite(value) && value > 0;
const isDate = (value) => typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value);
const direction = (value, reference) => value > reference ? 'up' : value < reference ? 'down' : 'flat';

function openingBars(day) {
  const bars = [];
  if (!Array.isArray(day?.bars)) return bars;
  for (const time of TIMES) {
    const bar = day.bars[bars.length];
    if (!bar || bar.time !== time || ![bar.open, bar.high, bar.low, bar.close].every(isPrice)
      || bar.high < Math.max(bar.open, bar.close) || bar.low > Math.min(bar.open, bar.close)) break;
    bars.push(bar);
  }
  return bars;
}

const hasEvidence = (day, bars = openingBars(day)) => bars.length > 0 || isPrice(day.close);

export function classifyOpeningPattern(day) {
  const bars = openingBars(day);
  if (!isPrice(day?.previousClose) || bars.length < 3) return { directions: [], label: '待补' };
  const references = [day.previousClose, bars[0].close, bars[1].close];
  const directions = bars.slice(0, 3).map((bar, i) => direction(bar.close, references[i]));
  return { directions, label: PATTERNS[directions.join(',')] || '含平' };
}
