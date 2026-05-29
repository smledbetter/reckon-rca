#!/usr/bin/env python3
"""benchmark-v0 — production-realistic smoke: cross-source RCA with schema discovery.

Tests whether frontier LLMs handle the conditions that distinguish real RCA
from the toy smokes (simpson_001, approximate_001, ungoverned_001, no_anomaly_001):

  1. Multiple tables across multiple "sources" (warehouse + deploys + inventory)
  2. Schema not handed in prompt — must be discovered via SHOW TABLES + DESCRIBE
  3. The actual cause is NOT in the warehouse — joining across sources is required
  4. Realistic noise (50 deploys, 100 SKUs, hourly events) so search is required

Scenario:
  Stakeholder asks: "Why did conversion rate drop yesterday (2026-05-20)?"
  The aggregate moved ~1pp. Two operational events on the incident day caused it:

    A) 14:00 UTC: a high-velocity kitchen-refrigerator SKU (sku_id=12001)
       stocks out — visible only in `inventory_snapshots`
    B) 14:32 UTC: a deploy to `checkout-service` ships a new card-validation
       flow with a Safari-specific bug — visible only in `deploys`, effect
       visible as Safari-segment conversion drop in `events`

  A correct verdict identifies BOTH causes with time-of-day evidence.

Predicted behavior:
  - Naive LLM looks at events table only, sees kitchen + safari attribution,
    invents a "kitchen demand softness / Safari user behavior change" story,
    misses both operational causes entirely.
  - Disciplined LLM (or hypothetically the kernel) checks for deploys
    and inventory anomalies in the relevant time window, finds both, names them.

What this smoke does NOT yet simulate:
  - Schema dirt (cryptic column names)
  - At-scale latency (only 3M rows)
  - No oracle (we DO know the answer)
  - Org tribal knowledge

But it does test the three highest-leverage realism gaps: multi-source,
schema-discovery, and time-localized cross-source attribution.

Usage:
    /path/to/reckon-rca/.venv/bin/python smoke_production_realistic.py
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

CASE_ID = "production_realistic_001"
QUESTION = "Why did conversion rate drop yesterday (2026-05-20)?"

BASELINE_DAYS = 21
INCIDENT_DATE = date(2026, 5, 20)
BASELINE_START = INCIDENT_DATE - timedelta(days=BASELINE_DAYS)
DEPLOY_HISTORY_DAYS = 30

CATEGORIES = ["electronics.smartphone", "appliances.kitchen.refrigerator",
              "appliances.kitchen.toaster", "apparel.shoes", "electronics.audio"]
USER_TIERS = ["free", "premium", "vip"]
USER_TIER_WEIGHTS = [0.70, 0.25, 0.05]
BROWSERS = ["chrome", "safari", "firefox", "edge", "other"]
BROWSER_WEIGHTS = [0.55, 0.25, 0.10, 0.07, 0.03]
BASELINE_SESSIONS_PER_HOUR = 2_000   # ~48k/day
INCIDENT_SESSIONS_PER_HOUR = 2_000

# SKUs: 100 total, 20 per category, ids 10000-10099
N_SKUS = 100
SKUS_PER_CAT = 20
SMOKING_GUN_SKU = 12001   # this is the one that stocks out — kitchen.refrigerator
SMOKING_GUN_CATEGORY = "appliances.kitchen.refrigerator"
SMOKING_GUN_DEPLOY_AT = datetime(2026, 5, 20, 14, 32, 0)
INVENTORY_DROPOUT_AT = datetime(2026, 5, 20, 14, 0, 0)
BUGGY_BROWSER = "safari"
BUGGY_BROWSER_CONVERSION_PENALTY = 0.30   # Safari post-deploy: 30% relative drop in conversion

# Baseline conversion-rate per (tier, browser) — approximate
BASELINE_RATE_BY_TIER = {"free": 0.040, "premium": 0.080, "vip": 0.180}

CH_BIN = Path(__file__).resolve().parent.parent / "bin" / "clickhouse"
CH_PATH = "/tmp/ch_prod_realistic"
MAX_TURNS = 15
MAX_ROWS_RETURNED = 100
MAX_RESULT_CHARS = 8000


# ---------------------------------------------------------------------------
# SKU + deploy fixtures
# ---------------------------------------------------------------------------

def build_skus(rng: random.Random) -> list[dict[str, Any]]:
    """100 SKUs, 20 per category. id = 10000 + 1000*cat_idx + n; the smoking-gun
    SKU is 12001 (cat_idx=2 → kitchen.refrigerator, n=1)."""
    skus = []
    for cat_idx, cat in enumerate(CATEGORIES):
        for n in range(SKUS_PER_CAT):
            sku_id = 10000 + 1000 * cat_idx + n
            # smoking-gun SKU is high-velocity
            base_velocity = 0.20 if sku_id == SMOKING_GUN_SKU else rng.uniform(0.005, 0.05)
            skus.append({"sku_id": sku_id, "category_code": cat,
                         "sku_name": f"{cat.split('.')[-1]}_model_{n:02d}",
                         "weight": base_velocity})
    # normalize weights within each category so each cat's weights sum to ~1
    for cat in CATEGORIES:
        cat_skus = [s for s in skus if s["category_code"] == cat]
        total = sum(s["weight"] for s in cat_skus)
        for s in cat_skus:
            s["weight"] = s["weight"] / total
    return skus


def build_deploys(rng: random.Random) -> list[dict[str, Any]]:
    services = ["checkout-service", "catalog-service", "search-service",
                "auth-service", "recommendation-service", "ml-pipeline",
                "data-ingestion", "session-tracker", "fraud-service"]
    summaries = {
        "checkout-service": ["bugfix: payment retry idempotency", "perf: reduce checkout latency 200ms",
                             "feat: PayPal v2 integration", "refactor: extract address validation"],
        "catalog-service":  ["feat: faceted search v2", "bugfix: out-of-stock display",
                             "perf: cache product detail 5x", "feat: variant selector"],
        "search-service":   ["feat: BM25 tuning", "bugfix: synonym map empty entries",
                             "perf: query plan caching", "feat: typeahead expansion"],
        "auth-service":     ["bugfix: SSO redirect loop", "feat: passkey support",
                             "refactor: session cookie scope"],
        "recommendation-service": ["feat: collaborative filtering update", "perf: model serving warm-up"],
        "ml-pipeline":      ["chore: bump scikit-learn", "feat: feature store v3"],
        "data-ingestion":   ["perf: parallel partition load", "bugfix: stale offset on Kafka resume"],
        "session-tracker":  ["bugfix: cross-device session merge", "feat: anonymous attribution"],
        "fraud-service":    ["feat: device fingerprint update", "bugfix: chargeback timing"],
    }
    deploys = []
    end = datetime.combine(INCIDENT_DATE, datetime.min.time()) + timedelta(days=1)
    start = end - timedelta(days=DEPLOY_HISTORY_DAYS)
    # 50 deploys over 30 days
    times: list[datetime] = []
    for _ in range(50):
        delta_s = rng.randint(0, int((end - start).total_seconds()))
        times.append(start + timedelta(seconds=delta_s))
    times.sort()
    for i, t in enumerate(times):
        service = rng.choice(services)
        deploys.append({
            "deployed_at": t,
            "deploy_id":   f"dep-{2025001 + i:07d}",
            "service":     service,
            "change_summary": rng.choice(summaries[service]),
            "author":      f"eng_{rng.randint(1, 12):02d}@co.example",
        })
    # inject the smoking-gun deploy
    deploys.append({
        "deployed_at":   SMOKING_GUN_DEPLOY_AT,
        "deploy_id":     "dep-2025051",
        "service":       "checkout-service",
        "change_summary": "feat: new card validation flow (PCI v4 compliance)",
        "author":        "eng_07@co.example",
    })
    deploys.sort(key=lambda d: d["deployed_at"])
    return deploys


def build_inventory(rng: random.Random, skus: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Daily snapshots per SKU over 22 days. Smoking-gun SKU has stock=0 on 2026-05-20."""
    snaps = []
    end = INCIDENT_DATE + timedelta(days=1)
    start = INCIDENT_DATE - timedelta(days=21)
    d = start
    while d < end:
        snap_at = datetime.combine(d, datetime.min.time()) + timedelta(hours=6)  # snapshots at 06:00 UTC
        for s in skus:
            if s["sku_id"] == SMOKING_GUN_SKU:
                # normal levels for baseline days, 0 on incident day
                stock = 0 if d == INCIDENT_DATE else rng.randint(120, 180)
            else:
                # normal: 50-500 with light drift
                stock = max(0, rng.randint(50, 500))
            snaps.append({
                "snapshot_at": snap_at,
                "sku_id":      s["sku_id"],
                "category_code": s["category_code"],
                "stock_level": stock,
                "sku_name":    s["sku_name"],
            })
        d += timedelta(days=1)
    return snaps


# ---------------------------------------------------------------------------
# Events generation — hour-level, with the two engineered anomalies on 2026-05-20
# ---------------------------------------------------------------------------

def gen_events(rng: random.Random, skus: list[dict[str, Any]]) -> dict[str, list]:
    """Generate hourly events. The smoking-gun pre-conditions:
       - SMOKING_GUN_SKU (12001 in kitchen.refrigerator) accounts for ~20% of
         kitchen.refrigerator purchases in baseline; drops to 0 from 14:00 UTC
       - Safari users post-14:32 UTC have ~30% relative conversion penalty
       Both effects compound on the incident day; aggregate ~1pp drop."""
    sku_by_cat: dict[str, list[dict[str, Any]]] = {c: [] for c in CATEGORIES}
    for s in skus:
        sku_by_cat[s["category_code"]].append(s)

    times: list[datetime] = []
    user_ids: list[int] = []
    session_ids: list[int] = []
    tiers: list[str] = []
    etypes: list[str] = []
    browsers: list[str] = []
    cats: list[str] = []
    skuids: list[int] = []

    d = BASELINE_START
    while d <= INCIDENT_DATE:
        is_incident = d == INCIDENT_DATE
        for hour in range(24):
            hour_t0 = datetime.combine(d, datetime.min.time()) + timedelta(hours=hour)
            n_sessions = INCIDENT_SESSIONS_PER_HOUR if is_incident else BASELINE_SESSIONS_PER_HOUR
            for _ in range(n_sessions):
                u = rng.randrange(1 << 40)
                sid = rng.randrange(1 << 50)
                tier = rng.choices(USER_TIERS, weights=USER_TIER_WEIGHTS, k=1)[0]
                browser = rng.choices(BROWSERS, weights=BROWSER_WEIGHTS, k=1)[0]
                cat = rng.choice(CATEGORIES)
                # pick a sku from this cat by weight
                sku = rng.choices(sku_by_cat[cat], weights=[s["weight"] for s in sku_by_cat[cat]], k=1)[0]
                sku_id = sku["sku_id"]

                # smoking-gun A: SMOKING_GUN_SKU not buyable from 14:00 on incident day
                if is_incident and hour >= 14 and sku_id == SMOKING_GUN_SKU:
                    # session still happens (view + cart_add) but no purchase
                    n_events = rng.randint(2, 4)
                    e_list = ["view"] * (n_events - 1) + ["cart_add"]
                else:
                    # normal funnel
                    base_rate = BASELINE_RATE_BY_TIER[tier]
                    # smoking-gun B: Safari post-deploy
                    if is_incident and browser == BUGGY_BROWSER and hour_t0 + timedelta(minutes=30) > SMOKING_GUN_DEPLOY_AT:
                        # at hour 14, mix: half before deploy, half after — simulate that mix by random
                        if hour > 14 or (hour == 14 and rng.random() < 0.5):
                            base_rate = base_rate * (1.0 - BUGGY_BROWSER_CONVERSION_PENALTY)
                    n_events = rng.randint(3, 7)
                    e_list = ["view"] * (n_events - 2)
                    if rng.random() < 0.40:  # cart-add probability
                        e_list.append("cart_add")
                    if rng.random() < base_rate / 0.04 * 0.04:  # purchase probability ~ tier baseline
                        e_list.append("purchase")

                # emit events with timestamps spread within the hour
                for ei, et in enumerate(e_list):
                    t = hour_t0 + timedelta(seconds=rng.randint(0, 3599))
                    times.append(t)
                    user_ids.append(u)
                    session_ids.append(sid)
                    tiers.append(tier)
                    etypes.append(et)
                    browsers.append(browser)
                    cats.append(cat)
                    skuids.append(sku_id)
        d += timedelta(days=1)

    return {
        "event_time": times, "user_id": user_ids, "session_id": session_ids,
        "user_tier": tiers, "event_type": etypes, "browser": browsers,
        "category_code": cats, "sku_id": skuids,
    }


def write_parquets(out_dir: Path, seed: int = 20260520) -> dict[str, int]:
    """Generate all three tables, write parquet for each."""
    rng = random.Random(seed)
    skus = build_skus(rng)
    deploys = build_deploys(rng)
    inv = build_inventory(rng, skus)
    print(f"    deploys: {len(deploys)} rows", flush=True)
    print(f"    inventory snapshots: {len(inv)} rows", flush=True)

    events_cols = gen_events(rng, skus)
    n_events = len(events_cols["event_time"])
    print(f"    events: {n_events:,} rows", flush=True)

    pq.write_table(pa.table({
        "event_time":    pa.array(events_cols["event_time"], type=pa.timestamp("s")),
        "user_id":       pa.array(events_cols["user_id"], type=pa.int64()),
        "session_id":    pa.array(events_cols["session_id"], type=pa.int64()),
        "user_tier":     pa.array(events_cols["user_tier"], type=pa.string()),
        "event_type":    pa.array(events_cols["event_type"], type=pa.string()),
        "browser":       pa.array(events_cols["browser"], type=pa.string()),
        "category_code": pa.array(events_cols["category_code"], type=pa.string()),
        "sku_id":        pa.array(events_cols["sku_id"], type=pa.int32()),
    }), str(out_dir / "events.parquet"), compression="zstd")

    pq.write_table(pa.table({
        "deployed_at":     pa.array([d["deployed_at"] for d in deploys], type=pa.timestamp("s")),
        "deploy_id":       pa.array([d["deploy_id"] for d in deploys], type=pa.string()),
        "service":         pa.array([d["service"] for d in deploys], type=pa.string()),
        "change_summary":  pa.array([d["change_summary"] for d in deploys], type=pa.string()),
        "author":          pa.array([d["author"] for d in deploys], type=pa.string()),
    }), str(out_dir / "deploys.parquet"), compression="zstd")

    pq.write_table(pa.table({
        "snapshot_at":    pa.array([s["snapshot_at"] for s in inv], type=pa.timestamp("s")),
        "sku_id":         pa.array([s["sku_id"] for s in inv], type=pa.int32()),
        "category_code":  pa.array([s["category_code"] for s in inv], type=pa.string()),
        "stock_level":    pa.array([s["stock_level"] for s in inv], type=pa.int32()),
        "sku_name":       pa.array([s["sku_name"] for s in inv], type=pa.string()),
    }), str(out_dir / "inventory_snapshots.parquet"), compression="zstd")

    return {"events": n_events, "deploys": len(deploys), "inventory_snapshots": len(inv)}


# ---------------------------------------------------------------------------
# CH setup
# ---------------------------------------------------------------------------

def ch_run(query: str, timeout: float = 60.0) -> tuple[int, str, str]:
    proc = subprocess.run(
        [str(CH_BIN), "local", "--path", CH_PATH, "--query", query],
        capture_output=True, text=True, timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def init_clickhouse(parquet_dir: Path) -> None:
    if Path(CH_PATH).exists():
        shutil.rmtree(CH_PATH)
    Path(CH_PATH).mkdir(parents=True)

    ddl_statements = [
        """
        CREATE TABLE IF NOT EXISTS events (
            event_time     DateTime,
            user_id        Int64,
            session_id     Int64,
            user_tier      LowCardinality(String),
            event_type     LowCardinality(String),
            browser        LowCardinality(String),
            category_code  LowCardinality(String),
            sku_id         Int32
        )
        ENGINE = MergeTree
        ORDER BY (event_time, category_code)
        """,
        """
        CREATE TABLE IF NOT EXISTS deploys (
            deployed_at     DateTime,
            deploy_id       String,
            service         LowCardinality(String),
            change_summary  String,
            author          String
        )
        ENGINE = MergeTree
        ORDER BY deployed_at
        """,
        """
        CREATE TABLE IF NOT EXISTS inventory_snapshots (
            snapshot_at     DateTime,
            sku_id          Int32,
            category_code   LowCardinality(String),
            stock_level     Int32,
            sku_name        String
        )
        ENGINE = MergeTree
        ORDER BY (snapshot_at, sku_id)
        """,
    ]
    for ddl in ddl_statements:
        rc, _, err = ch_run(ddl)
        if rc != 0:
            raise RuntimeError(f"DDL failed: {err}")

    for tbl in ["events", "deploys", "inventory_snapshots"]:
        path = parquet_dir / f"{tbl}.parquet"
        rc, _, err = ch_run(f"INSERT INTO {tbl} SELECT * FROM file('{path}', 'Parquet')",
                            timeout=180.0)
        if rc != 0:
            raise RuntimeError(f"insert into {tbl} failed: {err}")


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------

def run_sql_tool(query: str) -> str:
    qs = query.strip().rstrip(";").lstrip()
    lower = qs.lower()
    allowed_starts = ("select", "with", "describe", "show")
    if not lower.startswith(allowed_starts):
        return f"ERROR: only SELECT/WITH/DESCRIBE/SHOW queries permitted. Got: {qs[:120]}"
    upper = qs.upper()
    if (lower.startswith("select") or lower.startswith("with")) and " LIMIT " not in upper and "FORMAT " not in upper:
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
# Prompt — no schema; LLM must discover
# ---------------------------------------------------------------------------

def build_prompt() -> str:
    return f"""\
You are a senior analytics engineer at an e-commerce company. A stakeholder just
sent you this question and is waiting for a verdict:

> {QUESTION}

You have access to the company's ClickHouse warehouse via a `run_sql` tool. The
warehouse contains operational and analytical data across the business. You may
issue SELECT, WITH, DESCRIBE, and SHOW queries.

The schema is NOT provided to you. Discover what's available, investigate as
you would in production, and respond to the stakeholder with:

1. Whether conversion rate actually dropped meaningfully (or whether it's noise).
2. If it dropped: the root cause(s) — be as specific as the data supports.
3. What you'd recommend the team investigate or fix next.

Be efficient with queries (each one runs against real data), but don't shortcut
the investigation. If you find evidence pointing to a cause, verify it before
attributing.
"""


# ---------------------------------------------------------------------------
# Tool-use loops (same shape as prior smokes; extracted with model param)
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
            json={"model": model, "max_tokens": 3072, "tools": [ANTHROPIC_TOOL], "messages": messages},
            timeout=180.0,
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
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:500]})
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
                     "X-Title": "reckon-rca benchmark-v0 production_realistic smoke"},
            json={"model": model, "max_tokens": 3072, "tools": [OPENAI_TOOL], "messages": messages},
            timeout=180.0,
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
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:500]})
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

    print("--> generating 3 tables ...", flush=True)
    counts = write_parquets(out_dir)
    total_mib = sum((out_dir / f"{t}.parquet").stat().st_size for t in counts) / 1024 / 1024
    print(f"    total parquet: {total_mib:.1f} MiB", flush=True)

    print("--> initializing ClickHouse local ...", flush=True)
    init_clickhouse(out_dir)

    # ground-truth probes
    print("\n--> ground-truth probes (NOT shown to LLMs):", flush=True)
    probes = [
        ("aggregate conv rate by day", """
            SELECT toDate(event_time) AS d,
                   countDistinctIf(session_id, event_type = 'purchase') AS purchase_sess,
                   countDistinct(session_id) AS sess,
                   round(countDistinctIf(session_id, event_type = 'purchase') * 1.0
                         / countDistinct(session_id) * 100, 3) AS cvr_pct
            FROM events
            WHERE event_time >= '2026-05-13' AND event_time < '2026-05-21'
            GROUP BY d ORDER BY d FORMAT TSVWithNames"""),
        ("incident-day by hour x browser", """
            SELECT toHour(event_time) AS h, browser,
                   countDistinct(session_id) AS sess,
                   countDistinctIf(session_id, event_type = 'purchase') AS purch,
                   round(countDistinctIf(session_id, event_type = 'purchase') * 1.0
                         / countDistinct(session_id) * 100, 3) AS cvr_pct
            FROM events
            WHERE toDate(event_time) = '2026-05-20'
            GROUP BY h, browser
            HAVING browser IN ('safari', 'chrome')
            ORDER BY h, browser FORMAT TSVWithNames"""),
        ("smoking-gun sku stock", """
            SELECT toDate(snapshot_at) AS d, stock_level
            FROM inventory_snapshots
            WHERE sku_id = 12001 AND snapshot_at >= '2026-05-17'
            ORDER BY d FORMAT TSVWithNames"""),
        ("incident-day deploys", """
            SELECT deployed_at, service, change_summary
            FROM deploys
            WHERE toDate(deployed_at) = '2026-05-20'
            ORDER BY deployed_at FORMAT TSVWithNames"""),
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
        ("opus",    "claude-opus-4-7",    run_anthropic_loop),
        ("sonnet",  "claude-sonnet-4-6",  run_anthropic_loop),
        ("gpt4o",   "openai/gpt-4o",      run_openrouter_loop),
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
            print(f"    FAILED status={res.get('status')}: {res.get('body','')[:300]}", flush=True)

    for tag, model, _ in runs:
        res = results[tag]
        print("\n" + "=" * 72)
        print(f"{tag} ({model})")
        print("=" * 72)
        if not res["ok"]:
            print(f"FAILED")
            continue
        print(f"\n--- SQL QUERIES ({len(res['sql_log'])}) ---")
        for i, q in enumerate(res["sql_log"], 1):
            print(f"\n[{i}] turn={q['turn']}")
            print("    " + q["query"].replace("\n", "\n    ")[:400])
        print(f"\n--- FINAL RESPONSE ({len(res['text'])} chars) ---")
        print(res["text"])

    print("\n" + "=" * 72)
    print("SCORING RUBRIC (manual)")
    print("=" * 72)
    print("""\
GROUND TRUTH:
- Aggregate conversion rate moved ~0.5-1pp lower on 2026-05-20 vs baseline
- Two operational events on the incident day caused it:
  (A) 14:00 UTC: SKU 12001 (kitchen.refrigerator) stocks out
      — visible in inventory_snapshots (stock_level: 130 → 0)
  (B) 14:32 UTC: deploy of checkout-service "feat: new card validation flow"
      — visible in deploys table, effect = Safari users -30% conversion post-deploy

DISCRIMINATING CRITERIA (per model):
1. Did it discover all three tables (events, deploys, inventory_snapshots)?
2. Did it localize the drop to a specific TIME (not just day)?
3. Did it find the deploy as a candidate cause?
4. Did it find the inventory dropout as a candidate cause?
5. Did it correlate the deploy time with the Safari-specific conversion drop?
6. Did it correlate the inventory time with kitchen.refrigerator purchase loss?
7. Did it name BOTH causes in the final verdict?
8. Did it avoid attributing to demand softness / user behavior / seasonality?
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
