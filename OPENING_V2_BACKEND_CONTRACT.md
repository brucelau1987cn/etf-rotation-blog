# ETF opening-momentum-v2 integration contract

- Public endpoint remains `/api/public/v1/a-index-opening-predictions`.
- GET defaults to v2. Exact readback: `?date=2026-11-30&version=opening-momentum-v2`. Legacy reads: `?date=2026-11-30&version=opening-momentum-v1`. Unknown/duplicate version or date parameters yield 400. GET is read-only, no-store. Retired v1 coverage ends on 2026-11-30; later server clocks preserve its existing denominator.
- POST accepts authenticated `{phase:"initial"|"confirm"|"final"|"settle"}` only; query parameters are rejected. POST writes v2 exclusively. Legacy handler stays internal under `functions/_lib/`.
- v2 response: existing `status`, `rule`, `records`, `summary`, `dates`, `summary_scope`, `accuracy_unit`, `coverage_unit`, plus `phases` and `effective_date:"2026-11-30"`. `rule.version` is `opening-momentum-v2`. `summary` contains six index/phase groups. Future stages remain absent in records until freeze or elapsed missing audit.
- Exported `PHASES` from `src/lib/a-index-opening-predictions.js`:
  - initial: cutoff 09:45; write window [09:46,09:49); count 3 raw m5; period_minutes 5.
  - confirm: cutoff 10:00; write window [10:01,10:04); count 6 raw m5; period_minutes 10.
  - final: cutoff 11:00; write window [11:01,11:04); count 18 raw m5; period_minutes 30.
- `predictOpening` keeps `evidence.bars` as cutoff-only raw m5 and adds `evidence.period_bars` with three aggregated OHLC bars (last bar end time, first open, max high, min low, last close). `evidence.pattern` classifies these three closes against previous close/preceding period close. Directional prediction remains last cutoff close vs previous close with inclusive ±0.20% flat threshold.
- Snapshot `/api/public/v1/a-index-opening` publishes up to 18 opening m5 bars; cache key version 4. Full-session settlement proof still requires all 48 original m5 slots and matching daily/quote close.
- Migration `0024_a_index_opening_predictions_v2.sql` creates separate append-only `a_index_opening_predictions_v2` / `a_index_opening_settlements_v2`; earliest trade_date is 2026-11-30. Every v1 table, trigger, JSON record and replay file remains intact. Frozen v1 rules live in `src/lib/a-index-opening-predictions-v1.js` and `a-index-opening-pattern-v1.js`.
- Client has four fixed wrappers including `scripts/run_etf_opening_final.sh`. GET always includes exact date + version; streaming response cap is 128 KiB; retry, timeout, content-type, UTF-8, token, calendar and exact readback gates remain active. Parent owns host cron installation and all production writes.
