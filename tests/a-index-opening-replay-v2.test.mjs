import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {predictOpening, RULE} from '../src/lib/a-index-opening-predictions.js';
test('v2 dated replay archives six genuine cutoff-only three-period results independent of formal accuracy',async()=>{
 const a=JSON.parse(await readFile(new URL('../src/data/opening-replays/2026-11-30-v2.json',import.meta.url),'utf8'));
 assert.equal(a.mode,'historical_replay');assert.equal(a.include_in_accuracy,false);assert.equal(a.rule_version,'opening-momentum-v2');assert.equal(RULE.version,a.rule_version);assert.equal(a.date,'2026-11-30');assert.equal(a.records.length,6);
 const prices=[3592.76,3617.87,3625.45,5985.17,6111.94,6123.26],directions=['down','up','up','flat','up','up'];
 const seen=new Set();a.records.forEach((r,i)=>{seen.add(`${r.symbol}/${r.phase}`);const expected=predictOpening({previousClose:r.previous_close,bars:r.evidence.bars},r.phase);assert.equal(r.cutoff_price,prices[i]);assert.equal(r.prediction,directions[i]);assert.equal(r.prediction,expected.prediction);assert.deepEqual(r.evidence.period_bars,expected.evidence.period_bars);assert.equal(r.evidence.period_bars.length,3);assert.equal(r.frozen_at,null);assert.equal(r.hit,null);assert.equal(r.evidence_hash,createHash('sha256').update(JSON.stringify(r.evidence)).digest('hex'));assert.ok(Date.parse(r.quote_at)<=Date.parse(a.computed_at));assert.equal(r.evidence.bars.length,{initial:3,confirm:6,final:18}[r.phase]);assert.equal(r.cutoff,{initial:'09:45',confirm:'10:00',final:'11:00'}[r.phase]);});assert.equal(seen.size,6);
});
