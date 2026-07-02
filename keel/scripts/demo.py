#!/usr/bin/env python3
"""End-to-end demo of the ML-001 pipeline on a synthetic corpus.

Runs the full loop: event log -> person-period dataset -> leakage audit ->
temporal split -> heuristic baseline + hazard model -> §7.3 metrics ->
prediction log -> morning triage view. Produces the founding metric:
"Keel flagged N of M troubled files an average of D days before the
crisis surfaced."
"""

from __future__ import annotations

import sys
from collections import defaultdict
from datetime import timedelta

import numpy as np
import pandas as pd

from keel import MODEL_VERSION
from keel.features import build_dataset, compute_corridor_baselines, DEFAULT_CORRIDOR_BASELINES
from keel.heuristic import score_file
from keel.model import KeelHazardModel
from keel.serving import PredictionLog, morning_triage, triage_file
from keel.synth import generate_corpus
from keel.validation import (CRISIS_EVENT_TYPES, brier_score, c_index,
                             crisis_times, leakage_audit, precision_at_k,
                             reliability_curve, temporal_split)

N_FILES = 250
SEED = 7


def main() -> int:
    print(f"=== Kedge ML-001 demo pipeline (synthetic corpus, n={N_FILES}) ===\n")

    # 1. corpus
    store, labels = generate_corpus(n_files=N_FILES, seed=SEED)
    outcomes = pd.Series([l.outcome.value for l in labels.values()]).value_counts()
    print("[1] Corpus:", dict(outcomes))

    # 2. corridor baselines (computed — n > 50)
    closed = [fid for fid, l in labels.items() if l.outcome.value != "FELL_THROUGH"]
    baselines = compute_corridor_baselines(store, closed)
    print("[2] Corridor baselines (days from execution):",
          {k.split(".")[-1]: round(v, 1) for k, v in baselines.items()})

    # 3. person-period dataset
    df = build_dataset(store, labels, baselines)
    print(f"[3] Person-period rows: {len(df)} from {df.file_id.nunique()} files "
          f"(fallout weeks: {(df.label == 'fallout').sum()}, "
          f"close weeks: {(df.label == 'close').sum()})")

    # 4. leakage audit (§7.2) — before any training run
    sample = df.file_id.drop_duplicates().sample(40, random_state=0).tolist()
    violations = leakage_audit(store, sample, labels, baselines)
    print(f"[4] Leakage audit: {'CLEAN' if not violations else 'VIOLATIONS'} "
          f"({len(violations)} findings on {len(sample)} files)")
    if violations:
        for v in violations[:5]:
            print("    ", v)
        return 1

    # 5. temporal split (§7.1) — never random
    train, calib, test = temporal_split(df)
    print(f"[5] Temporal split: train {train.file_id.nunique()} files / "
          f"calib {calib.file_id.nunique()} / test {test.file_id.nunique()}")

    # 6. fit hazard model + isotonic calibration
    model = KeelHazardModel().fit(train, calib)
    h_f, _ = model.hazards(test)
    print(f"[6] Model fit ({MODEL_VERSION}); test fallout-hazard mean "
          f"{h_f.mean():.3f} vs base rate {(test.label == 'fallout').mean():.3f}")

    # 7. §7.3 metrics on the temporal test set
    y_fall = (test.label == "fallout").astype(int).to_numpy()
    heur_scores = np.array([score_file(r._asdict() if hasattr(r, '_asdict') else r).score
                            for r in test.to_dict("records")])
    behind = test["milestone_latency_score"].fillna(0).to_numpy()

    print("\n[7] Validation (temporal test set):")
    print(f"    Brier (fallout week): model {brier_score(y_fall, h_f):.4f} | "
          f"base-rate {brier_score(y_fall, np.full_like(h_f, y_fall.mean())):.4f}")

    # weekly triage precision@3: rank test files within calendar weeks
    def weekly_rankings(score_of) -> dict:
        by_week = defaultdict(list)
        for i, r in enumerate(test.to_dict("records")):
            wk = r["week_start"].strftime("%G-W%V")
            by_week[(wk, r["week_start"])].append((score_of(i, r), r["file_id"], r["week_start"]))
        out = {}
        for (_, ws), items in by_week.items():
            ranked = [fid for _, fid, _ in sorted(items, reverse=True)]
            out[ws] = ranked
        return out

    p3_model = precision_at_k(store, weekly_rankings(lambda i, r: h_f[i]))
    p3_heur = precision_at_k(store, weekly_rankings(lambda i, r: heur_scores[i]))
    p3_behind = precision_at_k(store, weekly_rankings(lambda i, r: behind[i]))
    print(f"    precision@3 (crisis within 14d): model {p3_model:.2f} | "
          f"heuristic {p3_heur:.2f} | days-behind {p3_behind:.2f}")

    # cause-specific discrimination
    print("    C-index per fallout cause:")
    fall_rows = test[test.label == "fallout"]
    for cause in sorted(fall_rows.fallout_cause.dropna().unique()):
        y_c = ((test.label == "fallout") & (test.fallout_cause == cause)).to_numpy()
        print(f"      {cause:24s} {c_index(y_c, h_f):.3f}  (n={y_c.sum()})")

    # calibration reliability
    rel = reliability_curve(y_fall, h_f, n_bins=5)
    print("    Reliability (pred -> observed):",
          [f"{r.mean_pred:.2f}->{r.frac_pos:.2f}" for r in rel.itertuples()])

    # 8. the founding metric: flags vs crises, with lead time
    THRESH = 0.15
    flag_time, first_crisis = {}, {}
    for fid in test.file_id.unique():
        rows = test[test.file_id == fid].sort_values("week_start")
        hf_file, _ = model.hazards(rows)
        flagged = rows.week_start.iloc[np.argmax(hf_file > THRESH)] if (hf_file > THRESH).any() else None
        crises = crisis_times(store, fid)
        if crises:
            first_crisis[fid] = crises[0]
        if flagged is not None:
            flag_time[fid] = flagged
    troubled = set(first_crisis)
    caught = {fid for fid in troubled
              if fid in flag_time and flag_time[fid] <= first_crisis[fid]}
    leads = [(first_crisis[fid] - flag_time[fid]).total_seconds() / 86400 for fid in caught]
    print(f"\n[8] FOUNDING METRIC: Keel flagged {len(caught)} of {len(troubled)} troubled "
          f"files an average of {np.mean(leads):.1f} days before the crisis surfaced."
          if leads else "\n[8] No crises in test window.")

    # 9. prediction log + morning triage on in-flight snapshot
    plog = PredictionLog()
    latest = test.sort_values("week_start").groupby("file_id").tail(1)
    entries = []
    for r in latest.to_dict("records"):
        dist = model.predict_file(r)
        plog.record(r["file_id"], r["week_start"], MODEL_VERSION, r, dist.as_dict())
        entries.append(triage_file(r["file_id"], r, dist))
    ranked = morning_triage(entries)
    print(f"\n[9] Prediction log: {plog.count()} inferences recorded (append-only).")
    print("    Monday triage — top 5:")
    for e in ranked[:5]:
        print(f"      {e.file_id}  P(fallout)={e.p_fallout:.2f}  [{e.band}]"
              f"{'  HARD TRIGGER' if e.hard_trigger else ''}")
        print(f"        -> {e.recommended_action}")

    print("\n=== pipeline complete ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
