import numpy as np
import pytest

from keel.features import (FEATURE_CAP, FEATURE_NAMES, FEATURE_REGISTRY,
                           build_dataset)
from keel.heuristic import score_file
from keel.labels import TerminalOutcome
from keel.model import KeelHazardModel, feature_snapshot_hash
from keel.serving import PredictionLog, morning_triage, triage_file
from keel.synth import generate_corpus
from keel.validation import leakage_audit, temporal_split


@pytest.fixture(scope="module")
def corpus():
    return generate_corpus(n_files=120, seed=3)


@pytest.fixture(scope="module")
def dataset(corpus):
    store, labels = corpus
    return build_dataset(store, labels)


def test_feature_cap_and_registry_discipline():
    assert len(FEATURE_REGISTRY) <= FEATURE_CAP
    for f in FEATURE_REGISTRY:
        assert f.rationale, f"{f.name} missing rationale (§5.4 registry duty)"
        assert f.monotone in (-1, 0, 1)
        assert f.klass in ("static", "dynamic", "context")


def test_person_period_rows_are_survival_shaped(dataset, corpus):
    _, labels = corpus
    df = dataset
    assert set(FEATURE_NAMES) <= set(df.columns)
    # each file has at most one terminal week, as the last row
    for fid, g in df.groupby("file_id"):
        g = g.sort_values("week_start")
        terminal = g[g.label != "continue"]
        assert len(terminal) <= 1
        if len(terminal):
            assert terminal.index[-1] == g.index[-1]
    # fallout weeks carry causes; force majeure never appears (censored §4.2)
    causes = df[df.label == "fallout"].fallout_cause
    assert causes.notna().all()
    assert "FORCE_MAJEURE" not in set(causes)


def test_leakage_audit_clean_on_pipeline(corpus):
    store, labels = corpus
    fids = store.file_ids()[:25]
    assert leakage_audit(store, fids, labels, baselines={
        k: v for k, v in
        __import__("keel.features", fromlist=["DEFAULT_CORRIDOR_BASELINES"]).DEFAULT_CORRIDOR_BASELINES.items()
    }) == []


def test_temporal_split_no_file_overlap_and_ordered(dataset):
    train, calib, test = temporal_split(dataset)
    tr, ca, te = set(train.file_id), set(calib.file_id), set(test.file_id)
    assert not (tr & ca) and not (tr & te) and not (ca & te)
    assert train.exec_ts.max() <= calib.exec_ts.min()
    assert calib.exec_ts.max() <= test.exec_ts.min()


def test_model_trains_and_outputs_calibrated_distribution(dataset):
    train, calib, test = temporal_split(dataset)
    model = KeelHazardModel().fit(train, calib)
    h_f, h_c = model.hazards(test)
    assert ((0 <= h_f) & (h_f <= 1)).all() and ((0 <= h_c) & (h_c <= 1)).all()
    # model separates fallout weeks from the rest
    if (test.label == "fallout").sum() >= 3:
        assert h_f[(test.label == "fallout")].mean() > h_f[(test.label == "continue")].mean()

    row = test.iloc[-1].to_dict()
    dist = model.predict_file(row)
    total = dist.p_close_on_time + dist.p_close_late + dist.p_fallout
    assert abs(total - 1.0) < 1e-6
    assert set(dist.aux) == {"aux_appraisal_gap", "aux_conditions_issued",
                             "aux_deadline_missed"}
    if dist.cause_probs:
        assert abs(sum(dist.cause_probs.values()) - 1.0) < 0.05


def test_heuristic_flags_the_obvious_fire():
    quiet = {"week_index": 3}
    fire = {"week_index": 3, "gap_open_pct_price": 0.03, "deadlines_missed": 2,
            "distress_extensions": 1, "insurance_binding_failed": 1}
    assert score_file(quiet).score == 0
    r = score_file(fire)
    assert r.score >= 60 and r.band == "intervention" and len(r.reasons) == 4


def test_prediction_log_append_only_and_triage_ranks(dataset):
    train, calib, test = temporal_split(dataset)
    model = KeelHazardModel().fit(train, calib)
    plog = PredictionLog()
    entries = []
    for r in test.groupby("file_id").tail(1).head(10).to_dict("records"):
        dist = model.predict_file(r)
        plog.record(r["file_id"], r["week_start"], model.version, r, dist.as_dict())
        entries.append(triage_file(r["file_id"], r, dist))
    assert plog.count() == 10
    ranked = morning_triage(entries)
    risks = [(e.hard_trigger, e.p_fallout) for e in ranked]
    # hard triggers first, then descending risk
    assert risks == sorted(risks, key=lambda t: (not t[0], -t[1]))
    # snapshot hash is deterministic
    r = test.iloc[0].to_dict()
    assert feature_snapshot_hash(r) == feature_snapshot_hash(dict(r))
