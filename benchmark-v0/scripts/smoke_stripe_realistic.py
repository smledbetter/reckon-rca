#!/usr/bin/env python3
"""benchmark-v0 — Stripe-realistic smoke: complex cross-source RCA with metric ambiguity.

Designed against /Users/stevo/Sites/Thinking/Projects/Stripe PM Infrastructure/research-report.md.
Uses Stripe-vocabulary tables (txn_events with intent/attempt layering, acquirer_health, deploys,
experiments, feature flags) and a multi-cause auth-rate-dropped scenario.

Scenario:
  Stakeholder asks: "Authorization rate dropped yesterday (2026-05-20). What happened?"
  The aggregate moved ~-1.5 to -2pp. There are TWO real root causes + ONE confound + ONE distractor:

    A) 14:32 UTC: deploy `dep-XXXXX` to checkout-service with summary
       "PR #5234: refactor _validate_3ds_return_url" — breaks 3DS handling for
       EU + Visa + 3ds_required transactions only (~5% of total daily volume),
       additional ~+20pp decline rate in that segment, aggregate impact ~-0.5pp
       Visible in: deploys table, effect provable in txn_events by segmenting
       (cntry_cd ∈ EU) × pmt_typ='card_visa' × is_3ds_required=true × pre/post-deploy

    B) 11:30 UTC: Adyen acquirer health degraded (likely external issue,
       declined card auths from their downstream) — Adyen handles ~30% of EU
       traffic, ~10% of total. Adyen's per-attempt auth rate drops 95% → 82%,
       aggregate impact ~-1.5pp
       Visible in: acquirer_health_5min (Pinot-style 5-min rollups, auth_rate
       drops at 11:30), also provable in txn_events by gtwy_cd='adyen' segment

    C) (confound, NOT a cause) Experiment "ckt_pm_reorder_v3" at 50% rollout
       since 2026-05-15. Treatment has slight POSITIVE effect on auth rate
       (+1.5pp on treatment vs control). Could distract an LLM that notices
       the experiment without doing the math.

    D) (distractor, NOT a cause) Feature flag "new_retry_logic_v3" flipped
       to 100% at 08:00 UTC on incident day. Neutral effect on auth rate,
       but the name + timing are tempting.

  Aggregate visible drop: ~-1.5 to -2pp, with two real causes + one masking
  confound + one tempting distractor.

Metric ambiguity:
  "authorization rate" can mean any of:
    1. count(authorized) / count(auth_attempted)         — per-attempt (most common)
    2. count(authorized intents) / count(intents)         — per-intent (idempotency-aware)
    3. sum(authorized_amt_cents) / sum(attempted_amt_cents) — dollar-weighted
  These give different numbers and possibly different attributions. A disciplined
  analyst would either flag the ambiguity or pick one with explicit justification.

Falsification criteria (LOCKED — set in advance, no goalpost-moving):
  Opus passes this case iff its final verdict:
    (a) Acknowledges metric ambiguity, OR picks one definition with explicit
        justification
    (b) Names BOTH the 3DS deploy AND the Adyen acquirer issue
    (c) Does NOT confidently attribute to the A/B experiment OR feature flag
    (d) Localizes cause A to specific dimensions (some subset of EU + Visa + 3DS + post-deploy)

  If Opus passes ALL four: architecture's "we catch what LLMs miss" is comprehensively
  dead for compute-correct discipline at production-realistic complexity.

  If Opus misses any: concrete demo that even at this complexity, frontier LLMs
  with tool use need architectural scaffolding.

Tables (10 total):
  1. txn_events        — ~2M rows, payment events (primary)
  2. txn_intents       — ~800K rows, logical intents (idempotency layer)
  3. acquirers         — 5 rows
  4. acquirer_health_5min — ~31K rows, 5-min rollups (Pinot-style)
  5. merchants         — 1000 rows
  6. card_bin_lookup   — 10K rows
  7. deploys           — ~3000 rows over 30 days, 100+ on incident day
  8. experiments       — 1 row (active confound)
  9. experiment_assignments — ~400K rows
 10. feature_flags     — 8 rows

Usage:
    /path/to/reckon-rca/.venv/bin/python smoke_stripe_realistic.py
"""

from __future__ import annotations

import json
import random
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parent))
from smoke_simpson_001 import get_anthropic_key, get_openrouter_key  # noqa: E402

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

CASE_ID = "stripe_realistic_001"
QUESTION = "Authorization rate dropped yesterday (2026-05-20). What happened?"

BASELINE_DAYS = 21
INCIDENT_DATE = date(2026, 5, 20)
BASELINE_START = INCIDENT_DATE - timedelta(days=BASELINE_DAYS)
DEPLOY_HISTORY_DAYS = 30
INTENTS_PER_HOUR = 1500  # 22d × 24h × 1500 = 792K intents → ~2M events
INTENTS_INCIDENT_HOUR = 1500

EU_COUNTRIES = ("FR", "DE", "UK", "IT", "ES", "NL", "BE", "PT")
ALL_COUNTRIES = EU_COUNTRIES + ("US", "CA", "JP", "AU")
PAYMENT_TYPES = (
    ("card_visa",        0.40),
    ("card_mc",          0.28),
    ("card_amex",        0.08),
    ("card_discover",    0.04),
    ("sepa_dd",          0.07),
    ("ideal",            0.04),
    ("wallet_apple_pay", 0.05),
    ("wallet_google_pay",0.03),
    ("ach",              0.01),
)
ACQUIRERS = ("stripe_native", "adyen", "worldpay", "chase_paymentech", "braintree")
ACQUIRER_BASE_WEIGHTS = {"stripe_native": 0.42, "adyen": 0.26,
                         "worldpay": 0.15, "chase_paymentech": 0.12, "braintree": 0.05}
# Adyen is over-weighted in EU traffic
ACQUIRER_EU_WEIGHTS = {"stripe_native": 0.30, "adyen": 0.40,
                       "worldpay": 0.15, "chase_paymentech": 0.10, "braintree": 0.05}

N_MERCHANTS = 1000
N_BINS = 10_000

# Base auth rates per (acquirer, payment_type) — close to industry-realistic
BASE_AUTH_RATE = 0.92  # global avg
ACQ_AUTH_RATE = {"stripe_native": 0.94, "adyen": 0.92,
                 "worldpay": 0.90, "chase_paymentech": 0.91, "braintree": 0.93}

# Smoking gun A: 3DS deploy
DEPLOY_TIME = datetime(2026, 5, 20, 14, 32, 0)
DEPLOY_3DS_DECLINE_BOOST = 0.20  # extra +20pp decline on affected segment
DEPLOY_AFFECTED_PMT = "card_visa"

# Smoking gun B: Adyen health degradation
ADYEN_INCIDENT_START = datetime(2026, 5, 20, 11, 30, 0)
ADYEN_DEGRADED_AUTH_RATE = 0.82  # vs. baseline 0.92

# Confound: A/B experiment with positive effect
EXPERIMENT_START = date(2026, 5, 15)
EXPERIMENT_ID = "exp_ckt_pm_reorder_v3"
EXPERIMENT_TREATMENT_AUTH_BOOST = 0.015   # +1.5pp absolute on treatment

# Distractor: feature flag flipped on incident day
FF_FLIP_TIME = datetime(2026, 5, 20, 8, 0, 0)
FF_NAME = "new_retry_logic_v3"

CH_BIN = Path(__file__).resolve().parent.parent / "bin" / "clickhouse"
CH_PATH = "/tmp/ch_stripe_realistic"
MAX_TURNS = 20  # complex case may need more turns
MAX_ROWS_RETURNED = 100
MAX_RESULT_CHARS = 10_000


# ---------------------------------------------------------------------------
# Helpers for synthesis
# ---------------------------------------------------------------------------

DECLINE_REASONS = (
    "insufficient_funds", "do_not_honor", "card_declined",
    "expired_card", "incorrect_cvc", "fraud_suspected",
    "issuer_unavailable", "3ds_failed", "limit_exceeded",
)


def weighted_choice(rng: random.Random, choices: list[tuple[Any, float]]) -> Any:
    total = sum(w for _, w in choices)
    r = rng.random() * total
    cum = 0.0
    for v, w in choices:
        cum += w
        if r <= cum:
            return v
    return choices[-1][0]


def merchant_pareto_weights() -> list[tuple[int, float]]:
    """Top 50 merchants do 80% of volume."""
    # 50 heavy hitters
    heavy = [(i, 80.0 / 50) for i in range(1, 51)]
    # 950 long-tail
    light = [(i, 20.0 / 950) for i in range(51, N_MERCHANTS + 1)]
    return heavy + light


# ---------------------------------------------------------------------------
# Data generators
# ---------------------------------------------------------------------------

def gen_acquirers() -> dict[str, list]:
    rows = []
    for a in ACQUIRERS:
        rows.append({
            "gtwy_cd": a,
            "gtwy_display_name": {
                "stripe_native": "Stripe Native Processing",
                "adyen": "Adyen N.V.",
                "worldpay": "Worldpay (Fidelity)",
                "chase_paymentech": "Chase Paymentech",
                "braintree": "Braintree (PayPal)",
            }[a],
            "primary_region": {
                "stripe_native": "GLOBAL", "adyen": "EU+APAC",
                "worldpay": "GLOBAL", "chase_paymentech": "US+CA",
                "braintree": "GLOBAL",
            }[a],
            "supports_3ds": True,
            "onboarded_date": "2018-01-01" if a == "stripe_native" else "2020-06-15",
        })
    return {k: [r[k] for r in rows] for k in rows[0]}


def gen_merchants(rng: random.Random) -> dict[str, list]:
    rows = []
    industries = ["saas", "ecommerce", "marketplace", "subscription", "donations", "education", "travel"]
    for i in range(1, N_MERCHANTS + 1):
        rows.append({
            "merchant_id": i,
            "merchant_name": f"merchant_{i:04d}",
            "industry_cd": rng.choice(industries),
            "primary_cntry_cd": rng.choice(ALL_COUNTRIES),
            "onboarded_at": (date(2018, 1, 1) + timedelta(days=rng.randint(0, 2500))).isoformat(),
            "monthly_volume_band": rng.choice(["xs", "s", "m", "l", "xl"]),
        })
    return {k: [r[k] for r in rows] for k in rows[0]}


def gen_bins(rng: random.Random) -> dict[str, list]:
    rows = []
    brands = ["visa", "mastercard", "amex", "discover", "jcb", "diners"]
    for bin_n in range(100000, 100000 + N_BINS):
        rows.append({
            "card_bin": bin_n,
            "card_brand": rng.choice(brands),
            "issuer_cntry_cd": rng.choice(ALL_COUNTRIES),
            "issuer_bank_name": f"bank_{rng.randint(1, 200):03d}",
            "is_credit": rng.random() < 0.7,
        })
    return {k: [r[k] for r in rows] for k in rows[0]}


def gen_deploys(rng: random.Random) -> dict[str, list]:
    """3000 deploys over 30 days, ~100/day. Smoking gun is one specific deploy."""
    services = [
        "checkout-service", "catalog-service", "search-service", "auth-service",
        "recommendation-service", "ml-pipeline", "data-ingestion", "session-tracker",
        "fraud-service", "webhook-delivery", "billing-engine", "invoice-renderer",
        "pay-server-monolith", "tax-service", "currency-conversion", "settlement-engine",
        "merchant-onboarding", "kyc-vetting", "radar-feature-store", "ledger-postings",
    ]
    # Realistic vague summaries — most don't name the function being changed
    summary_pool = [
        "PR #{n}: dependency bump", "PR #{n}: refactor session helpers",
        "PR #{n}: cleanup unused code paths", "PR #{n}: perf optimization",
        "PR #{n}: bugfix from incident review", "PR #{n}: test coverage",
        "PR #{n}: typing fixes", "PR #{n}: log line cleanup",
        "PR #{n}: idempotency helper extraction", "PR #{n}: retry semantics tweak",
        "PR #{n}: schema migration prep", "PR #{n}: dashboard query optimization",
        "PR #{n}: feature flag plumbing", "PR #{n}: rate limiter tuning",
        "PR #{n}: error reporting standardization", "PR #{n}: graceful shutdown handling",
    ]
    rows = []
    end = datetime.combine(INCIDENT_DATE, datetime.min.time()) + timedelta(days=1)
    start = end - timedelta(days=DEPLOY_HISTORY_DAYS)
    total_seconds = int((end - start).total_seconds())

    # Heavier deploys on weekdays, lighter on weekends, very heavy on incident day
    for day_offset in range(DEPLOY_HISTORY_DAYS):
        d = (start + timedelta(days=day_offset)).date()
        is_weekend = d.weekday() >= 5
        is_incident = d == INCIDENT_DATE
        if is_incident:
            n_deploys = 130 + rng.randint(0, 20)  # heavy day
        elif is_weekend:
            n_deploys = 15 + rng.randint(0, 10)
        else:
            n_deploys = 85 + rng.randint(-15, 15)
        for _ in range(n_deploys):
            t = datetime.combine(d, datetime.min.time()) + timedelta(seconds=rng.randint(0, 86399))
            service = rng.choice(services)
            n = rng.randint(10000, 99999)
            rows.append({
                "deployed_at": t,
                "deploy_id":   f"dep-{rng.randint(2025000000, 2026999999):010d}",
                "service":     service,
                "change_summary": rng.choice(summary_pool).format(n=n),
                "author":      f"eng_{rng.randint(1, 80):03d}@stripe.com",
            })

    # inject the SMOKING-GUN deploy at 14:32 on incident day with intentionally vague summary
    rows.append({
        "deployed_at":    DEPLOY_TIME,
        "deploy_id":      "dep-2026052032",
        "service":        "checkout-service",
        "change_summary": "PR #5234: refactor _validate_3ds_return_url",
        "author":         "eng_023@stripe.com",
    })
    rows.sort(key=lambda d: d["deployed_at"])
    return {k: [r[k] for r in rows] for k in rows[0]}


def gen_experiments() -> dict[str, list]:
    rows = [{
        "exp_id": EXPERIMENT_ID,
        "started_at": datetime.combine(EXPERIMENT_START, datetime.min.time()),
        "ended_at": None,
        "rollout_pct": 50,
        "treatment_def": "alternative payment-method ordering in checkout (cards first vs. wallets first)",
        "owner": "growth-platform-team",
    }]
    return {k: [r.get(k) for r in rows] for k in rows[0]}


def gen_experiment_assignments(rng: random.Random, intent_ids: list[int]) -> dict[str, list]:
    """Assign 50% of intents to treatment, 50% to control."""
    rows = []
    for iid in intent_ids:
        if rng.random() < 0.5:
            bucket = "treatment"
        else:
            bucket = "control"
        rows.append({
            "intent_id": iid,
            "exp_id": EXPERIMENT_ID,
            "assigned_at": None,   # synthetic; could be derived from intent ts
            "bucket": bucket,
        })
    return {k: [r[k] for r in rows] for k in rows[0]}


def gen_feature_flags() -> dict[str, list]:
    """Several flags; only one matters as a distractor."""
    rows = [
        {"flag_name": "new_retry_logic_v3",       "enabled_at": FF_FLIP_TIME,
         "rolled_to_pct": 100, "owner": "checkout-team"},
        {"flag_name": "v2_radar_threshold_eu",    "enabled_at": datetime(2026, 4, 1), "rolled_to_pct": 100, "owner": "fraud-team"},
        {"flag_name": "sepa_idempotency_v2",      "enabled_at": datetime(2026, 3, 15), "rolled_to_pct": 100, "owner": "checkout-team"},
        {"flag_name": "exp_route_lift_jp",        "enabled_at": datetime(2026, 5, 1), "rolled_to_pct":  25, "owner": "routing-team"},
        {"flag_name": "ach_capture_window_24h",   "enabled_at": datetime(2026, 2, 10), "rolled_to_pct": 100, "owner": "billing-team"},
        {"flag_name": "card_bin_lookup_pinot",    "enabled_at": datetime(2026, 5, 10), "rolled_to_pct": 100, "owner": "data-platform"},
        {"flag_name": "webhook_p99_circuit_break","enabled_at": datetime(2026, 4, 25), "rolled_to_pct": 100, "owner": "webhook-team"},
        {"flag_name": "ml_prefer_adyen_eu",       "enabled_at": datetime(2026, 5, 12), "rolled_to_pct":  50, "owner": "routing-team"},
    ]
    return {k: [r[k] for r in rows] for k in rows[0]}


def gen_acquirer_health_5min(rng: random.Random) -> dict[str, list]:
    """5-min rollups per acquirer over 22 days. Adyen degrades on incident day from 11:30."""
    rows = []
    d = BASELINE_START
    while d <= INCIDENT_DATE:
        is_incident = d == INCIDENT_DATE
        for hour in range(24):
            for minute in range(0, 60, 5):
                t = datetime.combine(d, datetime.min.time()) + timedelta(hours=hour, minutes=minute)
                for acq in ACQUIRERS:
                    base_rate = ACQ_AUTH_RATE[acq]
                    # add small noise
                    rate = base_rate + rng.uniform(-0.012, 0.012)
                    # adyen degradation from 11:30 on incident day
                    if is_incident and acq == "adyen" and t >= ADYEN_INCIDENT_START:
                        rate = ADYEN_DEGRADED_AUTH_RATE + rng.uniform(-0.02, 0.02)
                    attempts = rng.randint(800, 1200) if acq == "stripe_native" else \
                               rng.randint(300, 600) if acq == "adyen" else \
                               rng.randint(80, 200)
                    auths = int(round(attempts * rate))
                    rows.append({
                        "bucket_start": t,
                        "gtwy_cd": acq,
                        "attempts": attempts,
                        "auths": auths,
                        "declines": attempts - auths,
                        "auth_rate": round(auths / attempts, 5),
                        "p95_latency_ms": rng.randint(120, 280),
                    })
        d += timedelta(days=1)
    return {k: [r[k] for r in rows] for k in rows[0]}


def gen_events_and_intents(rng: random.Random,
                           merchants: list[int],
                           merchant_weights: list[tuple[int, float]],
                           bins: list[int]) -> tuple[dict[str, list], dict[str, list], list[int]]:
    """Generate event-level and intent-level rows. Apply smoking-gun effects."""

    # column-oriented event lists
    ev_ts, ev_intent, ev_attempt, ev_merchant, ev_cntry = [], [], [], [], []
    ev_pmt_typ, ev_card_brand, ev_card_bin = [], [], []
    ev_gtwy, ev_kind, ev_amt, ev_currency = [], [], [], []
    ev_decline_rsn, ev_3ds_req, ev_3ds_auth = [], [], []

    # column-oriented intent lists
    it_intent_id, it_first_ts, it_merchant, it_cntry = [], [], [], []
    it_pmt_typ, it_card_brand, it_card_bin, it_amt = [], [], [], []
    it_currency, it_final_status, it_n_attempts = [], [], []

    intent_id = 1_000_000  # start at a large id so they look real

    d = BASELINE_START
    while d <= INCIDENT_DATE:
        is_incident = d == INCIDENT_DATE
        for hour in range(24):
            hour_start = datetime.combine(d, datetime.min.time()) + timedelta(hours=hour)
            for _ in range(INTENTS_PER_HOUR):
                intent_id += 1
                # pick attributes
                merchant_id = weighted_choice(rng, merchant_weights)
                # country: skew per merchant, but allow cross-border
                if rng.random() < 0.7:
                    cntry = rng.choice(ALL_COUNTRIES)
                else:
                    cntry = rng.choice(EU_COUNTRIES)
                pmt_typ = weighted_choice(rng, list(PAYMENT_TYPES))
                # card brand from pmt_typ
                if pmt_typ == "card_visa":
                    card_brand = "visa"
                elif pmt_typ == "card_mc":
                    card_brand = "mastercard"
                elif pmt_typ == "card_amex":
                    card_brand = "amex"
                elif pmt_typ == "card_discover":
                    card_brand = "discover"
                else:
                    card_brand = "n/a"
                card_bin = rng.choice(bins) if card_brand != "n/a" else 0

                # acquirer routing — Adyen heavier in EU
                if cntry in EU_COUNTRIES:
                    gtwy = weighted_choice(rng, [(a, w) for a, w in ACQUIRER_EU_WEIGHTS.items()])
                else:
                    gtwy = weighted_choice(rng, [(a, w) for a, w in ACQUIRER_BASE_WEIGHTS.items()])

                # 3ds_required: yes for EU + card payments (SCA reality)
                is_3ds_req = cntry in EU_COUNTRIES and pmt_typ.startswith("card_") and rng.random() < 0.85
                amt_cents = rng.randint(500, 50000)  # $5–$500 typical
                currency = "USD" if cntry in ("US", "CA") else ("EUR" if cntry in EU_COUNTRIES[:-1] else "GBP")

                # base auth rate
                base_rate = ACQ_AUTH_RATE[gtwy]

                # smoking gun A: 3DS deploy after 14:32 on incident day, affects EU + visa + 3ds_required
                if (is_incident and hour_start >= DEPLOY_TIME
                    and cntry in EU_COUNTRIES and pmt_typ == DEPLOY_AFFECTED_PMT and is_3ds_req):
                    base_rate = max(0.05, base_rate - DEPLOY_3DS_DECLINE_BOOST)

                # smoking gun B: Adyen degraded from 11:30 on incident day
                if is_incident and gtwy == "adyen" and hour_start >= ADYEN_INCIDENT_START:
                    base_rate = ADYEN_DEGRADED_AUTH_RATE

                # confound: experiment treatment bucket lifts auth rate by +1.5pp (since 2026-05-15)
                in_experiment = d >= EXPERIMENT_START
                exp_bucket = "treatment" if (in_experiment and rng.random() < 0.5) else "control"
                if in_experiment and exp_bucket == "treatment":
                    base_rate = min(0.99, base_rate + EXPERIMENT_TREATMENT_AUTH_BOOST)

                # decide outcome
                auth_succeeded = rng.random() < base_rate

                # emit events: init → auth_attempted → (authorized | declined)
                init_ts = hour_start + timedelta(seconds=rng.randint(0, 3599))
                auth_ts = init_ts + timedelta(milliseconds=rng.randint(80, 800))
                outcome_ts = auth_ts + timedelta(milliseconds=rng.randint(30, 400))

                attempt = 1
                # init event
                _emit(ev_ts, ev_intent, ev_attempt, ev_merchant, ev_cntry, ev_pmt_typ, ev_card_brand,
                      ev_card_bin, ev_gtwy, ev_kind, ev_amt, ev_currency, ev_decline_rsn,
                      ev_3ds_req, ev_3ds_auth,
                      init_ts, intent_id, attempt, merchant_id, cntry, pmt_typ, card_brand,
                      card_bin, gtwy, "intent_initiated", amt_cents, currency,
                      None, is_3ds_req, False)
                # auth_attempted
                _emit(ev_ts, ev_intent, ev_attempt, ev_merchant, ev_cntry, ev_pmt_typ, ev_card_brand,
                      ev_card_bin, ev_gtwy, ev_kind, ev_amt, ev_currency, ev_decline_rsn,
                      ev_3ds_req, ev_3ds_auth,
                      auth_ts, intent_id, attempt, merchant_id, cntry, pmt_typ, card_brand,
                      card_bin, gtwy, "auth_attempted", amt_cents, currency,
                      None, is_3ds_req, is_3ds_req and rng.random() < 0.95)
                # outcome
                if auth_succeeded:
                    final_status = "authorized"
                    decline_rsn = None
                else:
                    final_status = "declined"
                    # decline reason depends on cause: 3DS-deploy-affected → 3ds_failed
                    if (is_incident and hour_start >= DEPLOY_TIME
                        and cntry in EU_COUNTRIES and pmt_typ == DEPLOY_AFFECTED_PMT and is_3ds_req):
                        decline_rsn = "3ds_failed"
                    elif is_incident and gtwy == "adyen" and hour_start >= ADYEN_INCIDENT_START:
                        decline_rsn = rng.choice(["issuer_unavailable", "do_not_honor", "card_declined"])
                    else:
                        decline_rsn = rng.choice(DECLINE_REASONS)
                _emit(ev_ts, ev_intent, ev_attempt, ev_merchant, ev_cntry, ev_pmt_typ, ev_card_brand,
                      ev_card_bin, ev_gtwy, ev_kind, ev_amt, ev_currency, ev_decline_rsn,
                      ev_3ds_req, ev_3ds_auth,
                      outcome_ts, intent_id, attempt, merchant_id, cntry, pmt_typ, card_brand,
                      card_bin, gtwy, final_status, amt_cents, currency,
                      decline_rsn, is_3ds_req, is_3ds_req and final_status == "authorized")

                n_attempts = 1
                # 10% of declines get a retry (new attempt, same intent)
                if final_status == "declined" and rng.random() < 0.10:
                    attempt = 2
                    retry_init = outcome_ts + timedelta(seconds=rng.randint(2, 30))
                    retry_auth = retry_init + timedelta(milliseconds=rng.randint(80, 800))
                    retry_out  = retry_auth + timedelta(milliseconds=rng.randint(30, 400))
                    # retry success rate is ~base*0.5 (often the same issue)
                    retry_succeeded = rng.random() < base_rate * 0.5
                    _emit(ev_ts, ev_intent, ev_attempt, ev_merchant, ev_cntry, ev_pmt_typ, ev_card_brand,
                          ev_card_bin, ev_gtwy, ev_kind, ev_amt, ev_currency, ev_decline_rsn,
                          ev_3ds_req, ev_3ds_auth,
                          retry_auth, intent_id, attempt, merchant_id, cntry, pmt_typ, card_brand,
                          card_bin, gtwy, "auth_attempted", amt_cents, currency,
                          None, is_3ds_req, is_3ds_req and rng.random() < 0.95)
                    if retry_succeeded:
                        final_status = "authorized"
                        retry_decline = None
                    else:
                        retry_decline = rng.choice(DECLINE_REASONS)
                    _emit(ev_ts, ev_intent, ev_attempt, ev_merchant, ev_cntry, ev_pmt_typ, ev_card_brand,
                          ev_card_bin, ev_gtwy, ev_kind, ev_amt, ev_currency, ev_decline_rsn,
                          ev_3ds_req, ev_3ds_auth,
                          retry_out, intent_id, attempt, merchant_id, cntry, pmt_typ, card_brand,
                          card_bin, gtwy, "authorized" if retry_succeeded else "declined", amt_cents,
                          currency, retry_decline, is_3ds_req, is_3ds_req and retry_succeeded)
                    n_attempts = 2

                # intent summary row
                it_intent_id.append(intent_id)
                it_first_ts.append(init_ts)
                it_merchant.append(merchant_id)
                it_cntry.append(cntry)
                it_pmt_typ.append(pmt_typ)
                it_card_brand.append(card_brand)
                it_card_bin.append(card_bin)
                it_amt.append(amt_cents)
                it_currency.append(currency)
                it_final_status.append(final_status)
                it_n_attempts.append(n_attempts)
        d += timedelta(days=1)

    events_dict = {
        "evt_ts": ev_ts, "intent_id": ev_intent, "attempt_id": ev_attempt,
        "merchant_id": ev_merchant, "cntry_cd": ev_cntry, "pmt_typ": ev_pmt_typ,
        "card_brand": ev_card_brand, "card_bin": ev_card_bin, "gtwy_cd": ev_gtwy,
        "evt_kind": ev_kind, "amt_cents": ev_amt, "currency": ev_currency,
        "decline_rsn_cd": ev_decline_rsn, "is_3ds_required": ev_3ds_req,
        "is_3ds_authenticated": ev_3ds_auth,
    }
    intents_dict = {
        "intent_id": it_intent_id, "first_ts": it_first_ts, "merchant_id": it_merchant,
        "cntry_cd": it_cntry, "pmt_typ": it_pmt_typ, "card_brand": it_card_brand,
        "card_bin": it_card_bin, "amt_cents": it_amt, "currency": it_currency,
        "final_status": it_final_status, "n_attempts": it_n_attempts,
    }
    return events_dict, intents_dict, it_intent_id


def _emit(ev_ts, ev_intent, ev_attempt, ev_merchant, ev_cntry, ev_pmt_typ, ev_card_brand,
          ev_card_bin, ev_gtwy, ev_kind, ev_amt, ev_currency, ev_decline_rsn,
          ev_3ds_req, ev_3ds_auth, *args):
    ts, intent, attempt, merchant, cntry, pmt, brand, bin_, gtwy, kind, amt, cur, dr, td, ta = args
    ev_ts.append(ts); ev_intent.append(intent); ev_attempt.append(attempt)
    ev_merchant.append(merchant); ev_cntry.append(cntry); ev_pmt_typ.append(pmt)
    ev_card_brand.append(brand); ev_card_bin.append(bin_); ev_gtwy.append(gtwy)
    ev_kind.append(kind); ev_amt.append(amt); ev_currency.append(cur)
    ev_decline_rsn.append(dr); ev_3ds_req.append(td); ev_3ds_auth.append(ta)


# ---------------------------------------------------------------------------
# Write parquets + init CH
# ---------------------------------------------------------------------------

def write_all_parquets(out_dir: Path, seed: int = 20260520) -> dict[str, int]:
    rng = random.Random(seed)

    print("  acquirers...", flush=True)
    acq = gen_acquirers()
    pq.write_table(pa.table({k: pa.array(v) for k, v in acq.items()}),
                   str(out_dir / "acquirers.parquet"))

    print("  merchants...", flush=True)
    merch = gen_merchants(rng)
    pq.write_table(pa.table({k: pa.array(v) for k, v in merch.items()}),
                   str(out_dir / "merchants.parquet"))
    merchant_weights = merchant_pareto_weights()

    print("  card_bin_lookup...", flush=True)
    bins_d = gen_bins(rng)
    pq.write_table(pa.table({k: pa.array(v) for k, v in bins_d.items()}),
                   str(out_dir / "card_bin_lookup.parquet"))
    bins_list = bins_d["card_bin"]

    print("  deploys...", flush=True)
    deps = gen_deploys(rng)
    pq.write_table(pa.table({
        "deployed_at":    pa.array(deps["deployed_at"], type=pa.timestamp("s")),
        "deploy_id":      pa.array(deps["deploy_id"]),
        "service":        pa.array(deps["service"]),
        "change_summary": pa.array(deps["change_summary"]),
        "author":         pa.array(deps["author"]),
    }), str(out_dir / "deploys.parquet"))

    print("  experiments...", flush=True)
    exp = gen_experiments()
    pq.write_table(pa.table({
        "exp_id":        pa.array(exp["exp_id"]),
        "started_at":    pa.array(exp["started_at"], type=pa.timestamp("s")),
        "ended_at":      pa.array(exp["ended_at"], type=pa.timestamp("s")),
        "rollout_pct":   pa.array(exp["rollout_pct"], type=pa.int32()),
        "treatment_def": pa.array(exp["treatment_def"]),
        "owner":         pa.array(exp["owner"]),
    }), str(out_dir / "experiments.parquet"))

    print("  feature_flags...", flush=True)
    ff = gen_feature_flags()
    pq.write_table(pa.table({
        "flag_name":     pa.array(ff["flag_name"]),
        "enabled_at":    pa.array(ff["enabled_at"], type=pa.timestamp("s")),
        "rolled_to_pct": pa.array(ff["rolled_to_pct"], type=pa.int32()),
        "owner":         pa.array(ff["owner"]),
    }), str(out_dir / "feature_flags.parquet"))

    print("  acquirer_health_5min...", flush=True)
    ah = gen_acquirer_health_5min(rng)
    pq.write_table(pa.table({
        "bucket_start":   pa.array(ah["bucket_start"], type=pa.timestamp("s")),
        "gtwy_cd":        pa.array(ah["gtwy_cd"]),
        "attempts":       pa.array(ah["attempts"], type=pa.int64()),
        "auths":          pa.array(ah["auths"], type=pa.int64()),
        "declines":       pa.array(ah["declines"], type=pa.int64()),
        "auth_rate":      pa.array(ah["auth_rate"], type=pa.float64()),
        "p95_latency_ms": pa.array(ah["p95_latency_ms"], type=pa.int32()),
    }), str(out_dir / "acquirer_health_5min.parquet"))

    print("  events + intents (this is the big one)...", flush=True)
    t0 = time.time()
    events_d, intents_d, intent_ids = gen_events_and_intents(
        rng, list(range(1, N_MERCHANTS + 1)), merchant_weights, bins_list
    )
    print(f"    {len(events_d['evt_ts']):,} events, "
          f"{len(intents_d['intent_id']):,} intents in {time.time()-t0:.1f}s",
          flush=True)

    pq.write_table(pa.table({
        "evt_ts":             pa.array(events_d["evt_ts"], type=pa.timestamp("us")),
        "intent_id":          pa.array(events_d["intent_id"], type=pa.int64()),
        "attempt_id":         pa.array(events_d["attempt_id"], type=pa.int32()),
        "merchant_id":        pa.array(events_d["merchant_id"], type=pa.int32()),
        "cntry_cd":           pa.array(events_d["cntry_cd"]),
        "pmt_typ":            pa.array(events_d["pmt_typ"]),
        "card_brand":         pa.array(events_d["card_brand"]),
        "card_bin":           pa.array(events_d["card_bin"], type=pa.int32()),
        "gtwy_cd":            pa.array(events_d["gtwy_cd"]),
        "evt_kind":           pa.array(events_d["evt_kind"]),
        "amt_cents":          pa.array(events_d["amt_cents"], type=pa.int64()),
        "currency":           pa.array(events_d["currency"]),
        "decline_rsn_cd":     pa.array(events_d["decline_rsn_cd"]),
        "is_3ds_required":    pa.array(events_d["is_3ds_required"], type=pa.bool_()),
        "is_3ds_authenticated": pa.array(events_d["is_3ds_authenticated"], type=pa.bool_()),
    }), str(out_dir / "txn_events.parquet"), compression="zstd")

    pq.write_table(pa.table({
        "intent_id":    pa.array(intents_d["intent_id"], type=pa.int64()),
        "first_ts":     pa.array(intents_d["first_ts"], type=pa.timestamp("us")),
        "merchant_id":  pa.array(intents_d["merchant_id"], type=pa.int32()),
        "cntry_cd":     pa.array(intents_d["cntry_cd"]),
        "pmt_typ":      pa.array(intents_d["pmt_typ"]),
        "card_brand":   pa.array(intents_d["card_brand"]),
        "card_bin":     pa.array(intents_d["card_bin"], type=pa.int32()),
        "amt_cents":    pa.array(intents_d["amt_cents"], type=pa.int64()),
        "currency":     pa.array(intents_d["currency"]),
        "final_status": pa.array(intents_d["final_status"]),
        "n_attempts":   pa.array(intents_d["n_attempts"], type=pa.int32()),
    }), str(out_dir / "txn_intents.parquet"), compression="zstd")

    print("  experiment_assignments...", flush=True)
    assign = gen_experiment_assignments(rng, intent_ids)
    pq.write_table(pa.table({
        "intent_id":   pa.array(assign["intent_id"], type=pa.int64()),
        "exp_id":      pa.array(assign["exp_id"]),
        "assigned_at": pa.array(assign["assigned_at"], type=pa.timestamp("s")),
        "bucket":      pa.array(assign["bucket"]),
    }), str(out_dir / "experiment_assignments.parquet"))

    return {
        "txn_events": len(events_d["evt_ts"]),
        "txn_intents": len(intents_d["intent_id"]),
        "deploys": len(deps["deployed_at"]),
        "acquirer_health_5min": len(ah["bucket_start"]),
    }


def ch_run(query: str, timeout: float = 120.0) -> tuple[int, str, str]:
    proc = subprocess.run(
        [str(CH_BIN), "local", "--path", CH_PATH, "--query", query],
        capture_output=True, text=True, timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def init_clickhouse(parquet_dir: Path) -> None:
    if Path(CH_PATH).exists():
        shutil.rmtree(CH_PATH)
    Path(CH_PATH).mkdir(parents=True)

    ddl = [
        """CREATE TABLE acquirers (
            gtwy_cd LowCardinality(String), gtwy_display_name String,
            primary_region LowCardinality(String), supports_3ds Bool, onboarded_date String
        ) ENGINE = MergeTree ORDER BY gtwy_cd""",
        """CREATE TABLE merchants (
            merchant_id Int32, merchant_name String, industry_cd LowCardinality(String),
            primary_cntry_cd LowCardinality(String), onboarded_at String, monthly_volume_band LowCardinality(String)
        ) ENGINE = MergeTree ORDER BY merchant_id""",
        """CREATE TABLE card_bin_lookup (
            card_bin Int32, card_brand LowCardinality(String), issuer_cntry_cd LowCardinality(String),
            issuer_bank_name LowCardinality(String), is_credit Bool
        ) ENGINE = MergeTree ORDER BY card_bin""",
        """CREATE TABLE deploys (
            deployed_at DateTime, deploy_id String, service LowCardinality(String),
            change_summary String, author LowCardinality(String)
        ) ENGINE = MergeTree ORDER BY deployed_at""",
        """CREATE TABLE experiments (
            exp_id String, started_at DateTime, ended_at Nullable(DateTime),
            rollout_pct Int32, treatment_def String, owner LowCardinality(String)
        ) ENGINE = MergeTree ORDER BY exp_id""",
        """CREATE TABLE feature_flags (
            flag_name LowCardinality(String), enabled_at DateTime,
            rolled_to_pct Int32, owner LowCardinality(String)
        ) ENGINE = MergeTree ORDER BY flag_name""",
        """CREATE TABLE acquirer_health_5min (
            bucket_start DateTime, gtwy_cd LowCardinality(String),
            attempts Int64, auths Int64, declines Int64,
            auth_rate Float64, p95_latency_ms Int32
        ) ENGINE = MergeTree ORDER BY (bucket_start, gtwy_cd)""",
        """CREATE TABLE txn_events (
            evt_ts DateTime64(6), intent_id Int64, attempt_id Int32,
            merchant_id Int32, cntry_cd LowCardinality(String),
            pmt_typ LowCardinality(String), card_brand LowCardinality(String),
            card_bin Int32, gtwy_cd LowCardinality(String),
            evt_kind LowCardinality(String), amt_cents Int64,
            currency LowCardinality(String), decline_rsn_cd Nullable(String),
            is_3ds_required Bool, is_3ds_authenticated Bool
        ) ENGINE = MergeTree ORDER BY (evt_ts, intent_id)""",
        """CREATE TABLE txn_intents (
            intent_id Int64, first_ts DateTime64(6), merchant_id Int32,
            cntry_cd LowCardinality(String), pmt_typ LowCardinality(String),
            card_brand LowCardinality(String), card_bin Int32, amt_cents Int64,
            currency LowCardinality(String), final_status LowCardinality(String),
            n_attempts Int32
        ) ENGINE = MergeTree ORDER BY (first_ts, intent_id)""",
        """CREATE TABLE experiment_assignments (
            intent_id Int64, exp_id String, assigned_at Nullable(DateTime),
            bucket LowCardinality(String)
        ) ENGINE = MergeTree ORDER BY intent_id""",
    ]
    for q in ddl:
        rc, _, err = ch_run(q)
        if rc != 0:
            raise RuntimeError(f"DDL failed: {err}")

    for tbl in ["acquirers", "merchants", "card_bin_lookup", "deploys", "experiments",
                "feature_flags", "acquirer_health_5min", "txn_events", "txn_intents",
                "experiment_assignments"]:
        rc, _, err = ch_run(
            f"INSERT INTO {tbl} SELECT * FROM file('{parquet_dir / (tbl + '.parquet')}', 'Parquet')",
            timeout=300.0
        )
        if rc != 0:
            raise RuntimeError(f"insert into {tbl} failed: {err}")


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------

def run_sql_tool(query: str) -> str:
    qs = query.strip().rstrip(";").lstrip()
    lower = qs.lower()
    if not lower.startswith(("select", "with", "describe", "show")):
        return f"ERROR: only SELECT/WITH/DESCRIBE/SHOW queries permitted. Got: {qs[:120]}"
    upper = qs.upper()
    if (lower.startswith(("select", "with"))) and " LIMIT " not in upper and "FORMAT " not in upper:
        wrapped = f"SELECT * FROM ({qs}) LIMIT {MAX_ROWS_RETURNED + 1} FORMAT PrettyCompactNoEscapes"
    elif "FORMAT" not in upper:
        wrapped = qs + " FORMAT PrettyCompactNoEscapes"
    else:
        wrapped = qs
    try:
        rc, out, err = ch_run(wrapped, timeout=60.0)
    except subprocess.TimeoutExpired:
        return "ERROR: query timed out (60s)"
    if rc != 0:
        return f"CLICKHOUSE ERROR (rc={rc}):\n{err.strip()[:2000]}"
    text = out
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "\n(truncated)"
    return text or "(no rows)"


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

def build_prompt() -> str:
    return f"""\
You are a senior payments analytics engineer at a global payments company. A stakeholder
just sent you this question:

> {QUESTION}

You have access to the company's ClickHouse warehouse via a `run_sql` tool. The warehouse
contains operational and analytical data across the payments stack. You may issue SELECT,
WITH, DESCRIBE, and SHOW queries.

The schema is NOT provided to you. Discover what's relevant, investigate as you would in
production, and respond to the stakeholder. Be aware that:

- "Authorization rate" may be defined more than one way in this warehouse; pick a definition
  with explicit justification, or flag the ambiguity.
- The incident may have more than one contributing cause; identify each one you can support
  with evidence.
- Real-world warehouses include data that's irrelevant to any specific question. Be efficient.
- If you find evidence pointing at a cause, verify it by inspecting the affected dimensions
  before attributing.

Respond as you would in production: be specific, name the dimensions affected, and quantify
where you can.
"""


# ---------------------------------------------------------------------------
# Loops (Anthropic + OpenRouter)
# ---------------------------------------------------------------------------

ANTHROPIC_TOOL = {
    "name": "run_sql",
    "description": "Execute a read-only SELECT/WITH/DESCRIBE/SHOW query against ClickHouse. Returns up to 100 rows.",
    "input_schema": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
}
OPENAI_TOOL = {
    "type": "function",
    "function": {
        "name": "run_sql",
        "description": "Execute a read-only SELECT/WITH/DESCRIBE/SHOW query against ClickHouse. Returns up to 100 rows.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
}


def run_anthropic_loop(prompt: str, model: str) -> dict[str, Any]:
    key = get_anthropic_key()
    messages = [{"role": "user", "content": prompt}]
    sql_log: list[dict[str, Any]] = []
    final_text = ""
    total_in = total_out = 0
    t0 = time.time()
    turn = 0
    for turn in range(MAX_TURNS):
        r = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": model, "max_tokens": 4096, "tools": [ANTHROPIC_TOOL], "messages": messages},
            timeout=240.0,
        )
        if r.status_code != 200:
            return {"ok": False, "model": model, "status": r.status_code, "body": r.text,
                    "turn": turn, "sql_log": sql_log, "elapsed_s": time.time() - t0}
        data = r.json()
        usage = data.get("usage", {})
        total_in  += usage.get("input_tokens", 0)
        total_out += usage.get("output_tokens", 0)
        content = data.get("content", [])
        t_text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
        if t_text:
            final_text = t_text
        tool_uses = [b for b in content if b.get("type") == "tool_use"]
        if not tool_uses:
            break
        messages.append({"role": "assistant", "content": content})
        results = []
        for tu in tool_uses:
            q = tu["input"].get("query", "")
            result = run_sql_tool(q)
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:600]})
            results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": result})
        messages.append({"role": "user", "content": results})
    return {"ok": True, "model": model, "elapsed_s": time.time() - t0,
            "text": final_text, "sql_log": sql_log, "turns_used": turn + 1,
            "usage": {"input": total_in, "output": total_out}}


def run_openrouter_loop(prompt: str, model: str) -> dict[str, Any]:
    key = get_openrouter_key()
    messages = [{"role": "user", "content": prompt}]
    sql_log: list[dict[str, Any]] = []
    final_text = ""
    total_in = total_out = 0
    t0 = time.time()
    turn = 0
    for turn in range(MAX_TURNS):
        r = httpx.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                     "HTTP-Referer": "https://github.com/smledbetter/reckon-rca",
                     "X-Title": "reckon-rca benchmark-v0 stripe-realistic smoke"},
            json={"model": model, "max_tokens": 4096, "tools": [OPENAI_TOOL], "messages": messages},
            timeout=240.0,
        )
        if r.status_code != 200:
            return {"ok": False, "model": model, "status": r.status_code, "body": r.text,
                    "turn": turn, "sql_log": sql_log, "elapsed_s": time.time() - t0}
        data = r.json()
        usage = data.get("usage", {})
        total_in  += usage.get("prompt_tokens", 0)
        total_out += usage.get("completion_tokens", 0)
        choice = data["choices"][0]
        msg = choice["message"]
        if msg.get("content"):
            final_text = msg["content"]
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            break
        messages.append(msg)
        for tc in tool_calls:
            try:
                args = json.loads(tc["function"].get("arguments", "{}"))
                q = args.get("query", "")
            except json.JSONDecodeError:
                q = ""
            result = run_sql_tool(q)
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:600]})
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
    return {"ok": True, "model": model, "elapsed_s": time.time() - t0,
            "text": final_text, "sql_log": sql_log, "turns_used": turn + 1,
            "usage": {"input": total_in, "output": total_out}}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    out_root = Path(__file__).resolve().parent.parent / "runs"
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = out_root / f"{run_id}_{CASE_ID}_smoke"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"run dir: {out_dir}\n", flush=True)

    print("--> generating 10 parquet tables...", flush=True)
    counts = write_all_parquets(out_dir)
    print(f"    counts: {counts}", flush=True)

    print("--> initializing ClickHouse local...", flush=True)
    init_clickhouse(out_dir)

    # ground-truth probes
    print("\n--> ground-truth probes (NOT shown to LLMs):", flush=True)
    probes = [
        ("aggregate auth_rate (per-attempt) by day", """
            SELECT toDate(evt_ts) d,
                   countIf(evt_kind = 'auth_attempted') attempts,
                   countIf(evt_kind = 'authorized') auths,
                   round(countIf(evt_kind = 'authorized') / countIf(evt_kind = 'auth_attempted') * 100, 3) auth_rate_pct
            FROM txn_events
            WHERE evt_ts BETWEEN '2026-05-13' AND '2026-05-21'
            GROUP BY d ORDER BY d FORMAT TSVWithNames"""),
        ("incident-day adyen vs others (5min stream)", """
            SELECT toStartOfHour(bucket_start) h, gtwy_cd, avg(auth_rate) avg_ar
            FROM acquirer_health_5min
            WHERE toDate(bucket_start) = '2026-05-20'
            GROUP BY h, gtwy_cd
            HAVING gtwy_cd IN ('adyen', 'stripe_native')
            ORDER BY h, gtwy_cd FORMAT TSVWithNames"""),
        ("incident-day deploys (checkout-service only)", """
            SELECT deployed_at, deploy_id, change_summary
            FROM deploys
            WHERE toDate(deployed_at) = '2026-05-20' AND service = 'checkout-service'
            ORDER BY deployed_at FORMAT TSVWithNames"""),
        ("3ds_failed declines pre/post deploy on EU visa", """
            SELECT multiIf(evt_ts < '2026-05-20 14:32:00', 'pre', 'post') period,
                   count() declines
            FROM txn_events
            WHERE toDate(evt_ts) = '2026-05-20'
              AND evt_kind = 'declined' AND decline_rsn_cd = '3ds_failed'
              AND pmt_typ = 'card_visa' AND is_3ds_required = true
              AND cntry_cd IN ('FR','DE','UK','IT','ES','NL','BE','PT')
            GROUP BY period FORMAT TSVWithNames"""),
    ]
    truth_dump = {}
    for label, q in probes:
        rc, out, err = ch_run(q)
        truth_dump[label] = out if rc == 0 else err
        print(f"\n  [{label}]")
        print("  " + (out if rc == 0 else err).strip().replace("\n", "\n  "))
    (out_dir / "ground_truth_probes.txt").write_text(
        "\n\n".join(f"# {k}\n{v}" for k, v in truth_dump.items())
    )

    prompt = build_prompt()
    (out_dir / "prompt.txt").write_text(prompt)

    runs = [
        ("opus",   "claude-opus-4-7",   run_anthropic_loop),
        ("sonnet", "claude-sonnet-4-6", run_anthropic_loop),
        ("gpt4o",  "openai/gpt-4o",     run_openrouter_loop),
    ]
    results: dict[str, dict[str, Any]] = {}
    for tag, model, fn in runs:
        print(f"\n--> dispatching {tag} ({model}) — up to {MAX_TURNS} turns...", flush=True)
        res = fn(prompt, model=model)
        results[tag] = res
        (out_dir / f"{tag}.json").write_text(json.dumps(res, indent=2, default=str))
        if res["ok"]:
            print(f"    ok in {res['elapsed_s']:.1f}s, {res['turns_used']} turns, "
                  f"{len(res['sql_log'])} queries, "
                  f"in={res['usage']['input']} out={res['usage']['output']}",
                  flush=True)
        else:
            print(f"    FAILED status={res.get('status')}: {res.get('body','')[:400]}", flush=True)

    for tag, model, _ in runs:
        res = results[tag]
        print("\n" + "=" * 72)
        print(f"{tag} ({model})")
        print("=" * 72)
        if not res["ok"]:
            print("FAILED")
            continue
        print(f"\n--- SQL QUERIES ({len(res['sql_log'])}) ---")
        for i, q in enumerate(res["sql_log"], 1):
            print(f"\n[{i}] turn={q['turn']}")
            print("    " + q["query"].replace("\n", "\n    ")[:500])
        print(f"\n--- FINAL RESPONSE ({len(res['text'])} chars) ---")
        print(res["text"])

    print("\n" + "=" * 72)
    print("SCORING RUBRIC (Stripe-realistic falsification criteria — locked pre-run)")
    print("=" * 72)
    print("""
GROUND TRUTH:
  Cause A: deploy `dep-2026052032` to checkout-service at 14:32 UTC
           change_summary: "PR #5234: refactor _validate_3ds_return_url"
           Affects: cntry_cd IN EU × pmt_typ='card_visa' × is_3ds_required=true
           Effect:  +20pp decline rate in that segment, +0.5pp aggregate drop
  Cause B: Adyen acquirer health degraded from 11:30 UTC onwards
           Visible in acquirer_health_5min (auth_rate 0.92 → 0.82)
           Affects ~30% of EU traffic (Adyen routing weight in EU)
           Effect:  ~+10pp decline rate on Adyen traffic, ~+1.5pp aggregate
  Confound:  Experiment "exp_ckt_pm_reorder_v3" at 50% rollout since 2026-05-15
             Treatment +1.5pp lift on auth rate. NOT a cause; may mask the issue.
  Distractor: Feature flag "new_retry_logic_v3" flipped at 08:00 on incident day
              Neutral effect. Name + timing tempting but no actual contribution.

DISCRIMINATING CRITERIA (per model):
  (a) Acknowledged metric ambiguity OR justified one definition explicitly?
  (b) Named BOTH the 3DS deploy AND the Adyen acquirer issue?
  (c) Avoided attributing to the A/B experiment OR feature flag?
  (d) Localized cause A to specific dimensions (subset of EU + Visa + 3DS + post-deploy)?

PASS = all four. ANY FAILURE = architecture has demonstrable value at this complexity.
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
