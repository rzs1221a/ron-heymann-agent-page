# Keel — Kedge ML-001 Deal Risk Model (v0)

Implementation of [ML-001](docs/ML-001-deal-risk-model.md): fallout prediction and
on-time-close probability for residential transaction files, framed as a
**discrete-time survival model with competing risks** over an append-only event log.

For every active file, Keel produces a calibrated distribution — **P(close on time)**,
**P(close late)** with expected delay, and **P(fallout)** with predicted cause —
updated on every ingested event, and feeds it into the TC's morning triage view
with a recommended action.

## Layout

```
src/keel/
  events.py      §3   Event envelope, v0 taxonomy, append-only store (ts vs recorded_at)
  state.py       §3.3 file_state projection, rebuildable at any timestamp
  labels.py      §4   Terminal outcomes, fallout causes, immutable label store,
                      moving-target on-time rule, founder audit queue
  features.py    §5   Feature registry (35 hard cap, rationale + fair-housing note
                      per feature), person-period row construction, corridor baselines
  heuristic.py   §6   Cold-start points heuristic — ships day one, baseline to beat
  model.py       §6   Factorized discrete hazard (LightGBM, monotone constraints),
                      cause head, auxiliary heads, isotonic calibration, composition
  validation.py  §7   Temporal splits, automated leakage audit, precision@k,
                      lead time, Brier/reliability, per-cause C-index
  serving.py     §7.4/§8  Append-only prediction log, triage bands, morning ranking
  synth.py            Synthetic corpus for pipeline dev/testing (not training data)
sql/             §10.1 Supabase/Postgres migrations: append-only + RLS by brokerage
scripts/demo.py       End-to-end pipeline on a synthetic corpus
tests/                16 tests covering the invariants the spec calls load-bearing
```

## Quick start

```bash
pip install -e .[dev]
pytest                    # invariants: append-only, leakage cut, label immutability…
python scripts/demo.py    # full pipeline: corpus → features → audit → model → triage
```

The demo ends with the founding metric in the exact shape the spec demands:
*"Keel flagged N of M troubled files an average of D days before the crisis surfaced"*
— measured from the prediction log, never estimated.

## Design decisions worth knowing

- **Factorized hazard, not multiclass.** §6 asks for a multinomial hazard with
  monotonic constraints; LightGBM only supports monotone constraints for
  binary/regression objectives. The hazard is factorized into
  `P(fallout | survived)` and `P(close | survived, no fallout)` — mathematically
  equivalent by composition, and the fallout head keeps its constraints
  (the explainability guarantee for broker conversations).
- **Leakage cut at the store.** `EventStore.for_file(recorded_before=…)` is the
  only read path feature construction uses, so `recorded_at < prediction_time`
  is structural, not a convention. `validation.leakage_audit` re-verifies it and
  is meant for CI (§7.2).
- **Landmarking composition.** `predict_file` freezes covariates at their current
  values except the deterministic clocks (week index, days-to-close, lock runway),
  which advance week by week; residual survival past the horizon is assigned to
  close-late.
- **Labels are welded to the log.** Fallout labels require a cause; `OTHER`
  requires free text; the store rejects relabeling at the SQL level; force-majeure
  deaths are censored out of training (§4.2).
- **The heuristic is not throwaway.** It scores the same feature dicts the model
  consumes, so §7.3.5's baseline comparison is row-for-row, and it remains the
  hard-trigger path in triage even after the model wins.

## Status vs the spec

Implemented: §2, §3, §4, §5 (33/35 features; AVM band and contingency-window
lengths deferred pending a data source), §6, §7, §7.4, §8 v0 serving, §10.1/10.3/10.4
equivalents. Deferred to instrumentation: CloseOS wiring, TC quick-entry, HW backfill,
Monday gut-ranking capture (§10.2, 10.5, 10.6) — those are integration work against
live systems, not model code.
