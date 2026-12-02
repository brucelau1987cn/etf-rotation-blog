# ETF sequence-path shadow research

The sequence-path component runs as an isolated research sidecar. It does not feed production scores, actions, levels, positions, or formal execution.

## Reproducibility boundary

Frozen source, model, tokenizer and runtime revisions belong in a private reproducibility ledger. Public pages and static JSON expose only model-agnostic parameters required for display and audit. Scheduled inference uses a pre-provisioned isolated runtime and local finalized data cache.

## Generate

```bash
python3 scripts/generate_kronos_shadow.py --batch-size 8
```

Public artifact:

```text
public/data/model-lab/a-share-path-shadow.json
```

Private append-only history remains under `data/local/` and is excluded from Git and static publication.

## Frozen inference policy

- 89 formal rotation ETFs through the last published legacy edition (2026-12-01) and until the approved effective session; 95 from that finalized qfq session onward. The 91-rotation version is for isolated rehearsal.
- qfq and final daily bars only
- latest 256 bars; minimum 96 for newer ETFs
- OHLC input
- five real Shanghai/Shenzhen trading sessions
- deterministic single-path inference
- isolated CPU runtime

The output is a research path, not a confidence interval. Raw OHLC envelope violations are preserved and marked in `quality.raw_ohlc_valid`.

## Publication gates

The nightly pipeline requires:

- `mode=shadow_research_only`
- both production-change flags set to false
- `production_role=display_and_audit_only`
- final qfq formal-rotation basis
- current trade date
- full coverage for the finalized qfq session’s rotation universe (89/89 or 95/95 in production; 91/91 in rehearsal)
- five strictly increasing ISO `YYYY-MM-DD` sessions after the model date, with matching dates and integer session numbers `1..5` in every item and finite OHLC values
- exact symbol-set match with the formal rotation universe
- strict recursive public schema with unknown and sensitive keys rejected

Prepare records `kronos_status` and `kronos_artifact` in the v2 manifest. The sidecar hash identifies the exact bytes checked, including invalid bytes for diagnosis. A missing or unreadable sidecar has a null hash; the other five frozen snapshots still require SHA-256 values. A valid older snapshot is `lkg` with its original model date, and its bytes remain untouched.

Nightly publication requires a current sidecar: `soft_fail` blocks handoff/publication even if content is marked ready. The current release contract has no no-sidecar publication mode. Regenerate a valid current snapshot and rerun prepare before publishing. The dashboard batch validator, also used by the ordinary stage publisher and CI, applies the same forecast checks alongside its existing pool and batch-date checks. The nightly publisher binds the validated model date and prepared hash to the candidate Git blob, including on recovery.


The 21:20 chain dispatches `scripts/update_a_share_cache_nightly.py` with the
system Python. The updater uses the dedicated Kronos Python, pins the inference
session to the import receipt and read-only cache, then checks the written
sidecar independently. The expanded-member import requires 96 eligible bars
ending on that session. Inference consumes no more than 256 rows from one
verified source per added member. The ordinary-stage dashboard gate uses the
sidecar’s qfq date even when the dated premarket formal plan has already expanded.
