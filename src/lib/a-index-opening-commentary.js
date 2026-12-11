import { PHASES, predictOpening } from './a-index-opening-predictions.js';

const OHLC = ['time', 'open', 'high', 'low', 'close'];
const TONE = { up: '偏强', down: '偏弱', mixed: '方向待定' };
const price = new Intl.NumberFormat('zh-CN', { maximumSignificantDigits: 17 });
const point = value => `${price.format(value)}点`;
const trend = ([a, b, c]) => a < b && b < c ? 'up' : a > b && b > c ? 'down' : a === b && b === c ? 'flat' : 'mixed';
const structureText = { up: '逐级抬升', down: '逐级下移', flat: '持平', mixed: '未形成连续同向结构' };
const priorPhase = { confirm: 'initial', final: 'confirm' };
const priorName = { confirm: '初判', final: '确认' };

function analyze({ phase, previous_close, evidence }) {
  if (!Object.hasOwn(PHASES, phase) || evidence?.bars?.length !== PHASES[phase].count) return null;
  let frozen;
  try {
    frozen = predictOpening({ previousClose: previous_close, bars: evidence.bars }, phase);
  } catch {
    return null;
  }
  const { period_bars: bars, pattern } = frozen.evidence;
  const [a, b, c] = bars;
  const open = a.open;
  const high = Math.max(...bars.map(bar => bar.high));
  const low = Math.min(...bars.map(bar => bar.low));
  const closeTrend = trend(bars.map(bar => bar.close));
  const highTrend = trend(bars.map(bar => bar.high));
  const lowTrend = trend(bars.map(bar => bar.low));
  const freshHigh = c.high > Math.max(a.high, b.high);
  const freshLow = c.low < Math.min(a.low, b.low);
  const lostOpen = b.close >= open && c.close < open;
  const regainedOpen = b.close <= open && c.close > open;
  const faded = high > Math.max(open, previous_close) && c.close < open && c.close < b.close && c.high < high;
  const bounce = low < Math.min(open, previous_close) && c.close > b.close && c.close < open;
  const tone = ((closeTrend === 'up' && highTrend !== 'down' && c.close > open) ||
    (regainedOpen && c.close > a.close && c.high > b.high && c.low > b.low)) ? 'up'
    : ((closeTrend === 'down' && lowTrend !== 'up') || faded) ? 'down' : 'mixed';
  const upper = bar => bar.high - Math.max(bar.open, bar.close);
  const lower = bar => Math.min(bar.open, bar.close) - bar.low;
  const longWick = (part) => part(c) > 0 && part(c) > Math.max(part(a), part(b)) && part(c) >= (c.high - c.low) / 3;
  const wick = [longWick(upper) && '上影拉长，冲高遇阻', longWick(lower) && '下影拉长，低位有承接'].filter(Boolean).join('；');
  const gap = open > previous_close ? '高开' : open < previous_close ? '低开' : '平开';
  const position = lostOpen ? '第三根跌回开盘线下方' : regainedOpen ? '第三根收复开盘线'
    : `截点在开盘线${c.close > open ? '上方' : c.close < open ? '下方' : '附近'}`;
  const extremes = [freshHigh && '第三根刷新阶段高点', freshLow && '第三根刷新阶段低点'].filter(Boolean).join('、');
  const bias = tone === 'up' ? '震荡偏强' : tone === 'down' ? (faded ? '冲高回吐、震荡偏空' : '重心下移、震荡偏空')
    : bounce ? '弱势反抽，方向待确认' : '区间震荡，方向待定';
  const support = point(Math.min(c.low, b.low));
  const resistance = point(Math.max(c.high, b.high));
  const watch = tone === 'up' ? `回踩守住近两根低点 ${support}，仍看整理后再攻；若跌破该位，转看上攻降温。`
    : tone === 'down' ? `若反抽受制于近两根高点 ${resistance}，仍看弱势整理；若收复该位并站稳，转看震荡修复。`
    : `站稳阶段高点 ${point(high)}，转看偏强；跌破阶段低点 ${point(low)}，转看偏弱。`;
  const verdict = tone === 'up' ? (longWick(upper) ? '多头占优，上攻遇阻，先看回踩承接' : '多头占优，回踩后看续攻')
    : tone === 'down' ? (faded ? '开盘上攻回吐，反抽先按修复看' : '收盘重心走低，关注反抽力度')
      : '多空仍在争夺，等价格走出区间';
  const highPhrase = closeTrend === 'up' && highTrend === 'down' ? '高点却逐级下移'
    : highTrend === 'mixed' ? '高点有反复' : `高点${structureText[highTrend]}`;
  const lowPhrase = lowTrend === 'mixed' ? '低点有反复' : `低点${structureText[lowTrend]}`;
  return {
    tone, headline: `${phase === 'final' ? '午后主看' : '主看'}${bias}。`,
    evidence: `${gap}，三根${PHASES[phase].period_minutes}分钟线走出${pattern.label}。收盘${structureText[closeTrend]}，${highPhrase}，${lowPhrase}。${[extremes, wick, position].filter(Boolean).join('；')}。`,
    watch, verdict: `今日定调：${verdict}。`,
  };
}

export function openingCommentary(row, prior) {
  const current = analyze(row);
  if (!current) return null;
  let transition = '';
  let continued = false;
  if (prior && prior.phase === priorPhase[row.phase] && prior.date === row.date && prior.symbol === row.symbol) {
    const previous = analyze(prior);
    if (previous) {
      const prefixMatches = row.previous_close === prior.previous_close && prior.evidence.bars.every((bar, i) =>
        OHLC.every(key => bar[key] === row.evidence.bars[i][key]));
      continued = prefixMatches && previous.tone === current.tone;
      transition = !prefixMatches ? '早段行情有修订，按本阶段证据研判。'
        : previous.tone === current.tone ? `维持${priorName[row.phase]}阶段的${TONE[current.tone]}判断。`
          : `较${priorName[row.phase]}，由${TONE[previous.tone]}转为${TONE[current.tone]}。`;
    }
  }
  return { ...current, transition, continued };
}
