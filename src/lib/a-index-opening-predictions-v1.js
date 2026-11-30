import { classifyOpeningPattern } from './a-index-opening-pattern-v1.js';

export const INDICES = Object.freeze([{symbol:'sh000001',name:'上证指数'}, {symbol:'sh000852',name:'中证1000'}]);
export const PHASES = Object.freeze({initial:{cutoff:'09:45',start:'09:46',end:'09:49',count:3},confirm:{cutoff:'10:30',start:'10:31',end:'10:34',count:12}});
export const RULE = Object.freeze({version:'opening-momentum-v1',threshold_pct:0.2,target:'当日收盘相对昨收的方向（±0.20%含边界为平）',method:'开盘动量启发式：初判取第3根、确认取第12根五分钟收盘相对昨收；开盘八法仅作旁证'});
const TIMES = ['09:35','09:40','09:45','09:50','09:55','10:00','10:05','10:10','10:15','10:20','10:25','10:30'];

export function predictOpening(day, phase) {
  const config = PHASES[phase];
  if (!config || !Array.isArray(day?.bars)) throw new Error('Invalid phase or bars');
  decimal(day.previousClose);
  const bars = day.bars.slice(0,config.count).map((bar,i) => {
    if (bar?.time !== TIMES[i]) throw new Error('Incomplete cutoff bars');
    const values = [bar.open,bar.high,bar.low,bar.close]; values.forEach(decimal);
    if (bar.high < Math.max(bar.open,bar.close) || bar.low > Math.min(bar.open,bar.close)) throw new Error('Invalid OHLC');
    return {time:bar.time,open:bar.open,high:bar.high,low:bar.low,close:bar.close};
  });
  if (bars.length !== config.count) throw new Error('Incomplete cutoff bars');
  const cutoffPrice = bars.at(-1).close;
  return {prediction:classifyDirection(cutoffPrice,day.previousClose),previous_close:day.previousClose,cutoff_price:cutoffPrice,cutoff:config.cutoff,
    evidence:{bars,pattern:classifyOpeningPattern({previousClose:day.previousClose,bars})}};
}

export function summarizeRecords(records) {
  return INDICES.flatMap(index => Object.keys(PHASES).map(phase => {
    const rows = records.filter(row => row.symbol === index.symbol && row.phase === phase);
    const frozen = rows.filter(row => row.status === 'frozen').length;
    const settled = rows.filter(row => row.status === 'frozen' && typeof row.hit === 'boolean').length;
    const hits = rows.filter(row => row.status === 'frozen' && row.hit === true).length;
    return {...index,phase,expected:rows.length,frozen,missing:rows.length-frozen,settled,hits,accuracy:settled ? hits/settled*100 : null,coverage:rows.length ? frozen/rows.length*100 : null};
  }));
}

function decimal(value) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) throw new Error('Invalid price');
  const match = /^(\d+)(?:\.(\d+))?(?:e([+-]?\d+))?$/.exec(String(value));
  const fraction = match[2] || '';
  const scale = fraction.length - Number(match[3] || 0);
  return {n: BigInt(match[1] + fraction) * (scale < 0 ? 10n ** BigInt(-scale) : 1n), scale: Math.max(0, scale)};
}

export function classifyDirection(close, previousClose) {
  const a = decimal(close), b = decimal(previousClose);
  const scale = Math.max(a.scale,b.scale);
  const x = a.n * 10n ** BigInt(scale-a.scale), y = b.n * 10n ** BigInt(scale-b.scale);
  const delta = (x-y)*500n;
  return delta > y ? 'up' : delta < -y ? 'down' : 'flat';
}
