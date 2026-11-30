import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {predictOpening} from '../src/lib/a-index-opening-predictions-v1.js';
const archiveUrl=new URL('../src/data/opening-replays/2026-11-30.json',import.meta.url);
test('archived replay has four reproducible cutoff-only results with genuine provenance and excludes scoring',async()=>{
 const a=JSON.parse(await readFile(archiveUrl,'utf8'));
 assert.equal(a.date,'2026-11-30');assert.equal(a.mode,'historical_replay');assert.equal(a.include_in_accuracy,false);assert.equal(a.rule_version,'opening-momentum-v1');assert.equal(a.source,'腾讯行情');assert.equal(a.records.length,4);
 assert.ok(Date.parse(a.computed_at)>=Date.parse('2026-11-30T10:34:00+08:00'));
 const keys=new Set();for(const r of a.records){keys.add(r.symbol+':'+r.phase);const result=predictOpening({previousClose:r.previous_close,bars:r.evidence.bars},r.phase);assert.equal(r.prediction,result.prediction);assert.equal(r.cutoff_price,result.cutoff_price);assert.equal(r.cutoff,result.cutoff);assert.equal(r.evidence.bars.length,r.phase==='initial'?3:12);assert.ok(r.quote_at.startsWith(a.date+'T'));assert.ok(Date.parse(r.quote_at)<=Date.parse(a.computed_at));assert.equal(r.evidence_hash,createHash('sha256').update(JSON.stringify(r.evidence)).digest('hex'));assert.equal(r.frozen_at,null);assert.equal(r.hit,null);}
 assert.equal(keys.size,4);assert.deepEqual(a.records.map(r=>r.prediction),['down','up','flat','up']);
});
test('page renders explicit dated replay results statically above formal ledger',async()=>{const page=await readFile(new URL('../src/pages/a-compass/opening.astro',import.meta.url),'utf8');for(const marker of ['openingReplay','data-opening-replay','历史回算结果','正式准确率单列','replay.prediction'])assert.ok(page.includes(marker),marker);assert.ok(page.indexOf('data-opening-replay')<page.indexOf('data-predictions'));assert.ok(page.includes('2026-11-30.json'));});
