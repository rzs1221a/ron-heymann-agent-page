# Kedge ML-001 — Deal Risk Model Specification

**Status:** Founding draft v0.1 · **Owner:** Z. Sellers · **System:** Keel
**Scope:** Fallout prediction and on-time-close probability for residential transaction files. This document defines the event schema, label taxonomy, feature design, model framing, validation protocol, and the instrumentation checklist for the Heymann Williams pilot. It is the founding document of Kedge's ML program and the future underwriting engine for Kedge Certified.

---

## 1. Purpose

Produce, for every active transaction file, a calibrated probability distribution over outcomes — updated on every event Keel ingests:

- **P(close on time)** — closes on or before contracted date
- **P(close late)** — closes after contracted date, with expected delay
- **P(fallout)** — deal dies, with predicted cause class

Three consumers of the score:

1. **Triage** (CloseOS): rank the TC's active files each morning by risk; surface the top interventions.
2. **Translation** (three-language rendering): the same score drives TC alert language, broker escalation language, client reassurance language.
3. **Underwriting** (Kedge Certified, later): the hazard model becomes the pricing engine for the closing guarantee. Every design decision below must survive contact with real money eventually — that constraint shapes v0 even though v0 carries no dollars.

The founding metric the pilot must produce: **"Keel flagged N of M troubled files an average of D days before the crisis surfaced."** Every prediction is logged at inference time so this number is measured, never estimated.

---

## 2. Problem framing: discrete-time survival with competing risks

This is **not** binary classification. Two structural facts force the survival framing:

**Censoring.** At any training snapshot, most files are still in flight. A classifier must throw them away or mislabel them; a survival model uses every observed week of every file, closed or not.

**Time-varying covariates.** Risk is not a property of the deal at signing — it evolves. The appraisal comes in Tuesday; the model must consume Tuesday.

**Framing:** discrete-time hazard model, weekly periods (residential escrow ≈ 30–60 days → 4–9 periods per file; weekly is the right resolution for TC triage; daily adds noise, not signal, at pilot scale).

- Transform each file into **person-period rows**: one row per (file, week-in-escrow), carrying all features known *as of that week's start* and the label of what happened *during* that week.
- **Competing risks:** in any week, a file can (a) continue, (b) close, or (c) fall out — with fallout subdivided by cause. Model as multinomial hazard: P(event type | survived to week t, features).
- Survival curves, expected-delay estimates, and cause-specific fallout probabilities all derive from the per-week hazards by composition.

Why this beats the alternatives at our scale: it is maximally data-efficient (a 6-week file yields 6 training rows, not 1), handles censoring natively, produces naturally calibratable probabilities, and runs on gradient-boosted trees — no deep learning required until the corpus earns it (§8).

---

## 3. Keel event schema

Append-only log. Events are immutable facts; state is always a derivation, never a stored truth. This log is simultaneously the operational spine, the feature source, and the training corpus.

### 3.1 Event envelope

```
event_id        ulid            // sortable, unique
file_id         ulid            // the transaction file
ts              timestamptz     // when it happened in the world
recorded_at     timestamptz     // when Keel learned of it (these differ; both matter)
type            text            // from taxonomy below, dot-namespaced
actor           jsonb           // {role: tc|buyer_agent|listing_agent|lender|title|inspector|client_buyer|client_seller|system, id}
payload         jsonb           // type-specific, schema-versioned
source          text            // manual|email_ingest|boldtrail|mls|doc_extract|api
confidence      real            // 1.0 for manual/API; extraction confidence for parsed sources
schema_version  int
```

The `ts` / `recorded_at` distinction is load-bearing: training features may only use information **recorded** before the prediction time, or you leak the future (§7.2).

### 3.2 Event taxonomy (v0)

Namespaced `domain.event`. The v0 set — deliberately small; every type below must be logged from file one at Heymann Williams:

**contract.** — `executed` (payload: price, contracted_close_date, financing_type, contingencies[], concessions, earnest_amount, listing_dom), `amended` (what changed), `extended` (new date, reason), `terminated` (initiator, stated_reason)

**inspection.** — `scheduled`, `completed`, `report_received` (issue_count, severity_max), `repair_request_sent` (item_count, est_cost), `repair_response` (accepted|countered|refused), `contingency_released`, `contingency_expired`

**appraisal.** — `ordered`, `scheduled`, `received` (value, vs_contract_delta), `gap_open` (amount), `gap_resolved` (mechanism: price_reduction|cash|split|escalation_clause), `waived`

**financing.** — `preapproval_verified` (lender, type), `application_submitted`, `conditions_issued` (count, classes[]), `condition_cleared`, `rate_locked` (rate, expiry), `lock_expiring`, `denial`, `clear_to_close`

**title.** — `search_ordered`, `commitment_received` (exception_count), `defect_found` (class: lien|judgment|boundary|probate|hoa_estoppel), `defect_cured`, `cpl_issued`

**insurance.** — `quote_requested`, `bound`, `binding_failed` (reason: roof_age|wind|flood_zone) — *corridor-critical: Florida insurability is a first-class fallout cause, not a footnote*

**comm.** — `message` (channel, from_role, to_role, response_latency_hrs, thread_id). No content stored in v0 — metadata only. Cadence and latency are the signal; sentiment extraction is a v2 feature and a privacy decision to make deliberately, not by default.

**docs.** — `requested` (doc_class), `received` (turnaround_hrs), `revised` (revision_n), `signed`

**milestone.** — `deadline_set` (class, date), `deadline_met`, `deadline_missed` (days_over), `deadline_moved` (delta_days, mover_role)

**closing.** — `scheduled`, `cd_issued`, `funds_confirmed`, `closed` (actual_date), `fell_through` (→ triggers labeling protocol §4)

### 3.3 Derived state

A `file_state` projection (rebuildable from the log at any timestamp) materializes current milestone, days-to-contracted-close, open contingencies, open conditions, and open defects. Features are computed from projections *as of* week boundaries — never from live state — so training and inference see identical feature semantics.

---

## 4. Label taxonomy

Labels are the scarcest asset in the company. Discipline here is worth more than any modeling cleverness.

### 4.1 Terminal outcomes (exactly one per file, immutable once set)

| Code | Definition |
|---|---|
| `CLOSED_ON_TIME` | Funded ≤ contracted close date (as of final mutually-executed amendment ≥14 days before close — see note) |
| `CLOSED_LATE` | Funded after; carries `delay_days` |
| `FELL_THROUGH` | Terminated; carries cause + week-of-death |

**The moving-target problem:** parties amend close dates precisely when deals struggle, so "on time vs. the latest amendment" would let the label absorb the failure. v0 rule: on-time is judged against the close date as of contract execution *or* any amendment executed for non-distress reasons (flagged by TC at amendment time: `distress: bool` on `contract.extended`). Crude, but it keeps the label honest. Revisit at v1 with data.

### 4.2 Fallout cause codes

`FIN_DENIAL` · `FIN_CONDITIONS` (buyer couldn't satisfy) · `APPRAISAL_GAP` · `INSPECTION_WALKAWAY` · `TITLE_DEFECT` · `INSURANCE_UNBINDABLE` · `BUYER_REMORSE` (contingency-window exit, no hard trigger) · `SELLER_DEFAULT` · `HOME_SALE_CONTINGENCY` (buyer's sale collapsed) · `FORCE_MAJEURE` (named storm, casualty — **excluded from model training and from Certified coverage**) · `OTHER` (requires free-text; audit monthly; if any theme exceeds ~10% of OTHER, promote it to a code)

### 4.3 Labeling protocol

- Terminal label assigned by the TC within 72h of close/termination, from a forced-choice form (no default selection).
- Cause requires citing the triggering event_id where one exists — this welds labels to the log.
- Founder audits 100% of fallout labels and 20% of closed labels for the first 200 files. Inter-rater checks begin when a second labeler exists.
- **Intermediate labels come free:** every `deadline_missed`, `gap_open`, `conditions_issued` is a self-labeling event usable for auxiliary prediction targets (e.g., P(appraisal gap) at week 1). These auxiliary targets matter at cold start because they're ~10× more frequent than fallout.

---

## 5. Feature design (v0: ≤ 35 features, hard cap)

At n<500 files, feature discipline *is* the model. Three classes:

### 5.1 Static (known at execution)

price / list ratio · price / corridor-median AVM band · financing_type (cash|conv|FHA|VA|jumbo) · contracted escrow length (days) · contingency structure (which, and window lengths) · earnest % of price · listing DOM pre-contract · property age & type · flood zone flag · HOA flag · buyer preapproval verified at execution (bool) · season (hurricane flag Jun–Nov) · concurrent home-sale contingency (bool)

### 5.2 Dynamic (per week, from the log)

- **Latency vs. corridor baseline:** for each milestone, days-late-vs-expected, where "expected" is the corridor's median latency for that milestone (bootstrap from TC priors for the first ~50 files, then compute). *This normalization is the moat feature — it requires local data density competitors don't have.*
- **Momentum:** events-per-week trend; docs.received turnaround trend; revision counts.
- **Communication health:** median response latency by role this week; longest silent gap; count of role-pairs with zero contact in 7 days (a stalled lender-TC channel is a leading indicator).
- **Open-risk inventory:** open conditions count & age, open defects, unresolved gap amount as % of price, days until next hard deadline, rate-lock runway vs. projected close.
- **Deadline behavior:** deadlines moved to date (count, cumulative delta), distress-flagged extensions.

### 5.3 Context

30-yr rate level & 4-week delta · corridor active-inventory delta · corridor median DOM. (Macro features earn their place only if temporal validation proves it — likely v1.)

### 5.4 Prohibited features — fair housing compliance (non-negotiable)

No protected-class attributes and **no proxies**: no borrower demographics, no names, no neighborhood racial/income composition, no school ratings, no census-tract demographic joins. Geographic features are permitted only at the physical-risk level (flood zone, wind zone) and corridor-wide market level — never neighborhood-comparative. When Certified launches, this model prices access to housing outcomes; ECOA/Fair-Housing-adjacent scrutiny should be assumed from day one. Document every feature's rationale in the feature registry. This section is a selling point to broker-owners, not a constraint to hide.

---

## 6. Model v0

- **Dataset:** person-period rows (§2). At 100 files × ~6 weeks ≈ 600 rows, ~15–25 fallout events. Small but workable for a regularized model with ≤35 features and auxiliary targets.
- **Model:** LightGBM, multiclass hazard (continue | close | fallout) with monotonic constraints where domain logic is unambiguous (e.g., risk non-decreasing in open-defect age). Monotonic constraints are cheap regularization *and* an explainability guarantee for broker conversations.
- **Cold-start scaffold (weeks 0–?):** a transparent points-based heuristic (open gap, missed deadline, silent lender channel, lock expiring, distress extension) ships in CloseOS on day one, so triage exists before the model does. The heuristic's own alerts get outcome-labeled — the scaffold generates training data for its replacement. Model replaces heuristic only when it beats it under §7's protocol. Expect the crossover somewhere between 80–150 labeled files; let the validation decide, not the calendar.
- **Calibration:** isotonic regression on temporal holdout. A triage tool survives miscalibration; an underwriting engine does not. Calibration is a first-class deliverable from v0 so the discipline exists before the dollars do.
- **Auxiliary heads:** P(appraisal gap), P(financing conditions > k), P(any deadline missed) — trained on the frequent intermediate labels; used both as standalone early-warning outputs and to regularize the sparse fallout head via shared trees/multi-task setup.

## 7. Validation protocol

### 7.1 Splits
**Temporal only. Never random.** Train on files executed before date T, evaluate on files after. Random splits leak corridor regime and inflate every metric — this is the single most common way a model like this lies to its builder.

### 7.2 Leakage audit
Before any training run: for each feature, verify computability from events with `recorded_at` < prediction time. Known traps already identified: `contract.terminated` metadata, distress flags entered retroactively, documents backfilled after close. Automate the audit; run it in CI.

### 7.3 Metrics (in order of decision relevance)
1. **Precision@k for weekly triage** — of the top-3 flagged files each week, how many developed a crisis within 14 days? This is the metric the TC feels and the founding stat cites.
2. **Lead time** — median days between first sustained high-risk flag and the crisis event.
3. **Calibration** — reliability curves + Brier score, per horizon (2-week, 4-week, terminal).
4. **Cause-specific discrimination** — C-index per fallout cause (financing risk and title risk are different models wearing one hat; check they're both real).
5. **Baselines to beat:** (a) the points heuristic, (b) "days behind schedule" alone, (c) TC's own gut ranking, collected weekly during pilot (ask her to rank her files Monday morning — 30 seconds, priceless benchmark, and it makes her a co-author of the system rather than its subject).

### 7.4 The prediction log
Every inference writes `(file_id, ts, model_version, feature_snapshot_hash, output_distribution)` to an append-only `predictions` table. This is the company's track record, the audit trail for Certified, and free future training data. It is not optional and it ships before the first score does.

## 8. Serving & roadmap

**v0 (pilot, this fall):** batch re-score on event ingest + nightly full pass. Single small instance; LightGBM inference is microseconds. Scores flow to CloseOS triage + three-language rendering thresholds (proposed: <5% fallout-risk → client surface stays green; 5–15% → broker visibility; >15% or any hard trigger → intervention language). Thresholds are product decisions — tune with the TC, not in the notebook.

**v1 (~300 labeled files):** dynamic features mature, corridor baselines computed rather than assumed, macro features tested, distress-label rework, second brokerage's data → first cross-brokerage generalization test (train on A, test on B — the result tells you whether Keel's moat is the model or the per-brokerage calibration; either answer is strategically useful).

**v2 (~1,000+ files):** sequence model over raw event streams (small transformer/SSM) challenges the feature-engineered GBM; distillation of the translation layer begins; Certified underwriting gate review — model may not price real dollars until: 12+ months temporal validation, Brier improvement over heuristic sustained across 2 market regimes, cause-specific calibration verified, adverse-selection analysis complete (whole-book mandatory enrollment, per §risk-structure memo, forthcoming).

## 9. Failure modes, stated plainly

- **Small-n overconfidence:** 20 fallout events cannot support 35 features without the auxiliary targets and monotonic constraints doing real work. If precision@3 doesn't beat the heuristic by v0 close, ship the heuristic and keep labeling. No shame; the log is the asset.
- **Regime shift:** a rate shock changes fallout physics. Mitigation: temporal validation, regime features at v1, and humility in the Certified gate.
- **Label gaming:** once scores drive attention (or later, guarantees), actors learn to feed the log. Manual events carry actor attribution for exactly this reason; audit trails from day one.
- **The quiet failure:** the model works and nobody changes behavior. The score must arrive inside the TC's Monday triage view with a recommended action, or it's a dashboard — and Kedge doesn't build dashboards.

## 10. Heymann Williams instrumentation checklist (do first)

1. Stand up `events` + `predictions` tables (Supabase, Kedge org) — append-only, RLS by brokerage.
2. Wire CloseOS actions to emit the §3.2 v0 taxonomy; add TC quick-entry for the ~8 event types that arrive by phone/email and won't auto-capture yet.
3. Ship the points heuristic in triage view, week one.
4. Labeling form (terminal + cause + triggering event_id), 72h SLA, founder audit queue.
5. Backfill: reconstruct event logs for the last 20–30 closed HW files from the file archives — imperfect, `confidence<1.0`, but it seeds corridor baselines and gives the leakage audit something to chew on before live data accumulates.
6. Monday ritual: TC gut-ranking capture (baseline 5c).

*The model is downstream of the log. The log starts when the first file is instrumented. Everything in this company now depends on how soon that is.*
