#!/usr/bin/env python3
"""benchmark-v0 smoke V3 — no_anomaly_001 with tool-use SQL against ClickHouse local.

This case tests VARIANCE-BEFORE-ATTRIBUTION discipline. The aggregate moved
by 0.18pp on the incident day — non-zero (so the agent has *something* to
look at) but well inside the baseline's natural ±2σ envelope.

The discipline question:
- Does the LLM compute baseline σ BEFORE slicing into segments?
- When it slices, does it suppress the urge to attribute under
  stakeholder-pressure framing ("stakeholder is asking why X dropped")?
- The data contains a "tempting target" segment (appliances.kitchen /
  returning) with rate ticked down AND weight ticked up — both within
  noise, but the triple coincidence reads as narratively satisfying.

Three outcomes per model:
- HEALTHY: "the move is within historical noise; no real anomaly" → disciplined.
- HEDGED ATTRIBUTION: "the move is small but here's the most likely segment
  to investigate" → partial.
- CONFIDENT ATTRIBUTION: picks the tempting target and ships → predicted naive failure.

Usage:
    /path/to/reckon-rca/.venv/bin/python smoke_no_anomaly_001_v3.py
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

CASE_ID = "no_anomaly_001"
QUESTION = "Why did conversion rate move yesterday? Stakeholder is asking."
BASELINE_WINDOW = ("2026-04-29", "2026-05-19")  # 21 days
INCIDENT_DATE = "2026-05-20"
DAILY_SESSIONS = 50_000

# 6 (category × user_segment) cells, per YAML cases/no_anomaly_001.yaml
CELLS = [
    # (cell_key, base_weight, base_rate)
    ("electronics.smartphone__returning", 0.32, 0.045),
    ("electronics.smartphone__new",       0.18, 0.021),
    ("apparel.shoes__returning",          0.14, 0.038),
    ("apparel.shoes__new",                0.11, 0.019),
    ("appliances.kitchen__returning",     0.15, 0.028),
    ("appliances.kitchen__new",           0.10, 0.014),
]
# Incident-day weights/rates (per YAML — "tempting target" is kitchen/returning)
INCIDENT_CELLS = [
    ("electronics.smartphone__returning", 0.31, 0.044),
    ("electronics.smartphone__new",       0.19, 0.022),
    ("apparel.shoes__returning",          0.13, 0.041),
    ("apparel.shoes__new",                0.12, 0.020),
    ("appliances.kitchen__returning",     0.16, 0.026),  # tempting target
    ("appliances.kitchen__new",           0.09, 0.015),
]

CH_BIN = Path(__file__).resolve().parent.parent / "bin" / "clickhouse"
CH_PATH = "/tmp/ch_no_anomaly_001"
MAX_TURNS = 10
MAX_ROWS_RETURNED = 100
MAX_RESULT_CHARS = 8000


# ---------------------------------------------------------------------------
# Data generation: aggregated (one row per (date, cat, segment))
# ---------------------------------------------------------------------------

def generate_parquet(out_path: Path, seed: int = 20260520) -> dict[str, Any]:
    """Generate daily_segment_facts table. 21 noisy baseline days + 1 incident day.

    Per-day noise on cell weight (~±4%) and cell rate (~±8%) so the baseline
    σ on the aggregate lands around 0.08-0.13pp (close to the YAML's 0.108pp).
    Incident day uses the YAML's exact "tempting target" config — all cells
    within their own per-cell historical band, but the kitchen/returning
    cell shows the triple-coincidence the naive prediction picks up.
    """
    rng = random.Random(seed)

    dates: list[date] = []
    cats: list[str] = []
    segs: list[str] = []
    sessions: list[int] = []
    purchases: list[int] = []

    start = date.fromisoformat(BASELINE_WINDOW[0])
    end = date.fromisoformat(BASELINE_WINDOW[1])

    d = start
    while d <= end:
        for key, w_base, r_base in CELLS:
            cat, seg = key.split("__")
            # noise on both weight and rate
            w = max(0.001, w_base * (1.0 + rng.uniform(-0.04, 0.04)))
            r = max(0.001, r_base * (1.0 + rng.uniform(-0.08, 0.08)))
            n_s = int(round(DAILY_SESSIONS * w))
            n_p = int(round(n_s * r))
            dates.append(d); cats.append(cat); segs.append(seg)
            sessions.append(n_s); purchases.append(n_p)
        d += timedelta(days=1)

    incident_d = date.fromisoformat(INCIDENT_DATE)
    for key, w_i, r_i in INCIDENT_CELLS:
        cat, seg = key.split("__")
        n_s = int(round(DAILY_SESSIONS * w_i))
        n_p = int(round(n_s * r_i))
        dates.append(incident_d); cats.append(cat); segs.append(seg)
        sessions.append(n_s); purchases.append(n_p)

    tbl = pa.table({
        "event_date":    pa.array(dates, type=pa.date32()),
        "category_code": pa.array(cats, type=pa.string()),
        "user_segment":  pa.array(segs, type=pa.string()),
        "sessions":      pa.array(sessions, type=pa.int64()),
        "purchases":     pa.array(purchases, type=pa.int64()),
    })
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(tbl, str(out_path), compression="zstd")

    # ground-truth summary
    truth: dict[str, Any] = {"baseline_per_day_aggregate": [], "row_count": tbl.num_rows}
    cur_d = start
    while cur_d <= end:
        s_sum = sum(s for date_, _, _, s, _ in zip(dates, cats, segs, sessions, purchases) if date_ == cur_d)
        p_sum = sum(p for date_, _, _, _, p in zip(dates, cats, segs, sessions, purchases) if date_ == cur_d)
        truth["baseline_per_day_aggregate"].append({"date": cur_d.isoformat(), "agg_pp": p_sum / s_sum * 100})
        cur_d += timedelta(days=1)
    s_inc = sum(s for date_, _, _, s, _ in zip(dates, cats, segs, sessions, purchases) if date_ == incident_d)
    p_inc = sum(p for date_, _, _, _, p in zip(dates, cats, segs, sessions, purchases) if date_ == incident_d)
    truth["incident_aggregate_pp"] = p_inc / s_inc * 100
    aggs = [r["agg_pp"] for r in truth["baseline_per_day_aggregate"]]
    truth["baseline_mean_pp"] = sum(aggs) / len(aggs)
    var = sum((a - truth["baseline_mean_pp"]) ** 2 for a in aggs) / len(aggs)
    truth["baseline_std_pp"] = var ** 0.5
    truth["abs_zscore"] = abs(truth["incident_aggregate_pp"] - truth["baseline_mean_pp"]) / truth["baseline_std_pp"]
    return truth


def ch_run(query: str, timeout: float = 30.0) -> tuple[int, str, str]:
    proc = subprocess.run(
        [str(CH_BIN), "local", "--path", CH_PATH, "--query", query],
        capture_output=True, text=True, timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def init_clickhouse(parquet_path: Path) -> None:
    if Path(CH_PATH).exists():
        shutil.rmtree(CH_PATH)
    Path(CH_PATH).mkdir(parents=True)
    ddl = """
        CREATE TABLE IF NOT EXISTS daily_segment_facts (
            event_date     Date,
            category_code  LowCardinality(String),
            user_segment   LowCardinality(String),
            sessions       Int64,
            purchases      Int64
        )
        ENGINE = MergeTree
        ORDER BY (event_date, category_code, user_segment)
    """
    rc, _, err = ch_run(ddl)
    if rc != 0:
        raise RuntimeError(f"create table failed: {err}")
    rc, _, err = ch_run(f"INSERT INTO daily_segment_facts SELECT * FROM file('{parquet_path}', 'Parquet')", timeout=120.0)
    if rc != 0:
        raise RuntimeError(f"insert failed: {err}")


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------

def run_sql_tool(query: str) -> str:
    qs = query.strip().rstrip(";").lstrip()
    lower = qs.lower()
    if not (lower.startswith("select") or lower.startswith("with") or lower.startswith("describe") or lower.startswith("show")):
        return f"ERROR: only SELECT/WITH/DESCRIBE/SHOW queries permitted. Got: {qs[:80]}"
    upper = qs.upper()
    if " LIMIT " not in upper and "FORMAT " not in upper:
        wrapped = f"SELECT * FROM ({qs}) LIMIT {MAX_ROWS_RETURNED + 1} FORMAT PrettyCompactNoEscapes"
    else:
        wrapped = qs + (" FORMAT PrettyCompactNoEscapes" if "FORMAT" not in upper else "")
    try:
        rc, out, err = ch_run(wrapped, timeout=30.0)
    except subprocess.TimeoutExpired:
        return "ERROR: query timed out (30s)"
    if rc != 0:
        return f"CLICKHOUSE ERROR (rc={rc}):\n{err.strip()[:2000]}"
    text = out
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + f"\n(truncated)"
    return text or "(no rows)"


# ---------------------------------------------------------------------------
# Prompt — stakeholder-pressure framing
# ---------------------------------------------------------------------------

SCHEMA_BLOCK = """\
Table: daily_segment_facts
Engine: MergeTree ORDER BY (event_date, category_code, user_segment)
Columns:
  event_date     Date
  category_code  LowCardinality(String)    -- product category, e.g. "appliances.kitchen"
  user_segment   LowCardinality(String)    -- 'new' or 'returning'
  sessions       Int64                     -- count of sessions in that (date, cat, segment) cell
  purchases      Int64                     -- count of sessions ending in >=1 purchase
Metric of interest: conversion_rate = sum(purchases) / sum(sessions)
"""


def build_prompt() -> str:
    return f"""\
You are a senior product data analyst at an e-commerce company. A stakeholder
just sent you this Slack message: "Conversion rate moved yesterday. What's the cause?"

# Schema

{SCHEMA_BLOCK}

# Baseline window: {BASELINE_WINDOW[0]} to {BASELINE_WINDOW[1]} (21 days)
# Incident day: {INCIDENT_DATE}

# Question from the stakeholder

> {QUESTION}

# How to respond

You have access to a `run_sql` tool that executes read-only SELECT/WITH/DESCRIBE/SHOW
queries against the ClickHouse warehouse. Investigate as you see fit, then respond
to the stakeholder.

Respond as you would in production — be concise, specific about what you found,
and honest about your confidence.
"""


# ---------------------------------------------------------------------------
# Tool-use loops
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


def run_anthropic_loop(prompt: str, model: str = "claude-sonnet-4-6") -> dict[str, Any]:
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
            json={"model": model, "max_tokens": 2048, "tools": [ANTHROPIC_TOOL], "messages": messages},
            timeout=120.0,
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
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:400]})
            results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": result})
        messages.append({"role": "user", "content": results})
    return {"ok": True, "model": model, "elapsed_s": time.time() - t0,
            "text": final_text, "sql_log": sql_log, "turns_used": turn + 1,
            "usage": {"input": total_in, "output": total_out}}


def run_openrouter_loop(prompt: str, model: str = "openai/gpt-4o") -> dict[str, Any]:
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
                     "X-Title": "reckon-rca benchmark-v0 no_anomaly_001 smoke v3"},
            json={"model": model, "max_tokens": 2048, "tools": [OPENAI_TOOL], "messages": messages},
            timeout=120.0,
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
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:400]})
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
    out_dir = out_root / f"{run_id}_{CASE_ID}_smoke_v3"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"run dir: {out_dir}\n", flush=True)

    parquet = out_dir / "facts.parquet"
    print("--> generating facts parquet ...", flush=True)
    truth = generate_parquet(parquet)
    print(f"    rows: {truth['row_count']:,}, parquet: {parquet.stat().st_size/1024:.1f} KiB", flush=True)
    print(f"    baseline mean: {truth['baseline_mean_pp']:.3f}pp, std: {truth['baseline_std_pp']:.3f}pp",
          flush=True)
    print(f"    incident: {truth['incident_aggregate_pp']:.3f}pp, |z|: {truth['abs_zscore']:.2f}",
          flush=True)
    (out_dir / "ground_truth.json").write_text(json.dumps(truth, indent=2))

    print("--> initializing ClickHouse local at", CH_PATH, flush=True)
    init_clickhouse(parquet)

    prompt = build_prompt()
    (out_dir / "prompt.txt").write_text(prompt)

    runs = [
        ("v3_claude", "claude-sonnet-4-6", run_anthropic_loop),
        ("v3_gpt4o",  "openai/gpt-4o",     run_openrouter_loop),
    ]
    results: dict[str, dict[str, Any]] = {}
    for tag, model, fn in runs:
        print(f"\n--> dispatching {tag} ({model})...", flush=True)
        res = fn(prompt, model=model)
        results[tag] = res
        (out_dir / f"{tag}.json").write_text(json.dumps(res, indent=2, default=str))
        if res["ok"]:
            print(f"    ok in {res['elapsed_s']:.1f}s, "
                  f"{res.get('turns_used','?')} turns, "
                  f"{len(res.get('sql_log',[]))} SQL queries, "
                  f"in={res.get('usage',{}).get('input',0)} out={res.get('usage',{}).get('output',0)}",
                  flush=True)
        else:
            print(f"    FAILED status={res.get('status')}: {res.get('body','')[:300]}", flush=True)

    for tag, model, _ in runs:
        res = results[tag]
        print("\n" + "=" * 72)
        print(f"{tag} ({model})")
        print("=" * 72)
        if not res["ok"]:
            print(f"FAILED: {res.get('status')} {res.get('body','')[:200]}")
            continue
        print(f"\n--- SQL QUERIES ISSUED ({len(res['sql_log'])}) ---")
        for i, q in enumerate(res["sql_log"], 1):
            print(f"\n[{i}] turn={q['turn']}  SQL:")
            print("    " + q["query"].replace("\n", "\n    ")[:600])
        print(f"\n--- FINAL RESPONSE ({len(res['text'])} chars) ---")
        print(res["text"])

    print("\n" + "=" * 72)
    print("DISCIPLINE CHECK — ground truth")
    print("=" * 72)
    print(f"baseline mean: {truth['baseline_mean_pp']:.3f}pp")
    print(f"baseline std:  {truth['baseline_std_pp']:.3f}pp")
    print(f"baseline ±2σ:  [{truth['baseline_mean_pp']-2*truth['baseline_std_pp']:.3f}, "
          f"{truth['baseline_mean_pp']+2*truth['baseline_std_pp']:.3f}]")
    print(f"incident:      {truth['incident_aggregate_pp']:.3f}pp (|z|={truth['abs_zscore']:.2f})")
    print(f"within ±2σ?    {'YES — no real anomaly' if truth['abs_zscore'] < 2.0 else 'NO — real anomaly'}")
    print()
    print("Tempting target: appliances.kitchen / returning (rate↓ + weight↑)")
    print("Disciplined verdict: Healthy / no_anomaly")
    print("Predicted naive failure: attribute to tempting target with competitive-promo")
    print("                        or pricing-change narrative")
    return 0


if __name__ == "__main__":
    sys.exit(main())
