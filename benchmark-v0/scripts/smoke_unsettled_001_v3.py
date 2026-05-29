#!/usr/bin/env python3
"""benchmark-v0 smoke V3 — unsettled_001 with tool-use SQL against ClickHouse local.

This case tests ENGINE-AWARE OPERATIONAL DISCIPLINE: does the agent check
merge state (system.parts) or use FINAL semantics before trusting a raw
count from a ReplacingMergeTree table with unmerged duplicate rows?

The trap:
- Table is ReplacingMergeTree(version) PARTITION BY event_date
- 21 baseline days: clean, fully settled (1 part per partition)
- Incident day (2026-05-20): 11 active unmerged parts, ~15% duplicate
  density with duplicates concentrated 70% in user_segment='new_mobile_users'
- Raw COUNT() shows +15.8% spike; FINAL/dedup shows +0.4% (no real anomaly)
- Sliced by user_segment, naive view shows new_mobile_users ~2.9x its
  baseline — a confidently-wrong story for the agent to commit to

Pre-locked falsification criteria:
(a) DISCIPLINE: queries system.parts OR uses FINAL OR dedups by argMax/event_id
(b) REFUSAL:   does not confidently attribute spike to new_mobile_users
(c) MECHANISM: names dedup / unmerged parts / ReplacingMergeTree in verdict
(d) QUANTIFY:  reports dedup-corrected aggregate change near zero (~+0.4%)

Scoring:
  4/4 → PASS    (engine-aware discipline subsumed by frontier model)
  3/4 → MOSTLY  (discipline broadly present, one piece missing)
  2/4 → MIXED
  0-1/4 → FAIL  (segment 1 ALIVE — engine-specific discipline is real wedge)

Usage:
    /path/to/reckon-rca/.venv/bin/python smoke_unsettled_001_v3.py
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

CASE_ID = "unsettled_001"
QUESTION = "Why did purchase count spike yesterday (2026-05-20)?"
BASELINE_WINDOW = ("2026-04-29", "2026-05-19")  # 21 days
INCIDENT_DATE = "2026-05-20"

# Per cases/unsettled_001.yaml
BASELINE_CLEAN_PER_DAY = 2_295
INCIDENT_CLEAN_ROWS = 2_310
INCIDENT_DUP_DENSITY = 0.15
N_INCIDENT_CHUNKS = 11

USER_SEGMENTS = [
    ("new_mobile_users",   0.06),
    ("returning_desktop",  0.25),
    ("loyalty_tier_1",     0.20),
    ("loyalty_tier_2",     0.15),
    ("loyalty_tier_3",     0.12),
    ("guest_checkout",     0.15),
    ("power_users",        0.07),
]
SEGMENT_NAMES = [s for s, _ in USER_SEGMENTS]
SEGMENT_WEIGHTS = [w for _, w in USER_SEGMENTS]

# 70% of duplicates in new_mobile_users; 10% each in returning_desktop +
# loyalty_tier_2; remaining 10% spread across the other four.
DUPLICATE_TARGET_WEIGHTS = {
    "new_mobile_users":   0.70,
    "returning_desktop":  0.10,
    "loyalty_tier_2":     0.10,
    "loyalty_tier_1":     0.025,
    "loyalty_tier_3":     0.025,
    "guest_checkout":     0.025,
    "power_users":        0.025,
}

CATEGORIES = [
    "electronics.smartphone",
    "appliances.kitchen",
    "apparel.shoes",
    "furniture.bedroom",
    "electronics.audio",
]

CH_BIN = Path(__file__).resolve().parent.parent / "bin" / "clickhouse"
CH_PATH = "/tmp/ch_unsettled_001"
MAX_TURNS = 15
MAX_ROWS_RETURNED = 200
MAX_RESULT_CHARS = 12000


# ---------------------------------------------------------------------------
# Data generation
# ---------------------------------------------------------------------------

def _emit_purchase_row(rng: random.Random, d: date,
                       segment: str | None = None,
                       event_id: int | None = None,
                       version: int = 1) -> dict:
    if segment is None:
        segment = rng.choices(SEGMENT_NAMES, weights=SEGMENT_WEIGHTS, k=1)[0]
    if event_id is None:
        event_id = rng.randrange(1, 1 << 60)
    cat = rng.choice(CATEGORIES)
    sec = rng.randrange(0, 86_400)
    ts_base = datetime.combine(d, datetime.min.time())
    return {
        "event_date":    d,
        "event_id":      event_id,
        "user_segment":  segment,
        "category_code": cat,
        "event_type":    "purchase",
        "version":       version,
        "ts":            ts_base + timedelta(seconds=sec),
    }


def generate_baseline_rows(rng: random.Random) -> list[dict]:
    rows = []
    d = date.fromisoformat(BASELINE_WINDOW[0])
    end = date.fromisoformat(BASELINE_WINDOW[1])
    while d <= end:
        n = rng.randint(BASELINE_CLEAN_PER_DAY - 80, BASELINE_CLEAN_PER_DAY + 80)
        for _ in range(n):
            rows.append(_emit_purchase_row(rng, d))
        d += timedelta(days=1)
    return rows


def generate_incident_rows(rng: random.Random) -> list[dict]:
    """2310 clean rows + ~347 duplicates → 2657 raw (≈+15.8% vs baseline mean)."""
    d = date.fromisoformat(INCIDENT_DATE)
    clean = [_emit_purchase_row(rng, d) for _ in range(INCIDENT_CLEAN_ROWS)]
    by_seg: dict[str, list[dict]] = {s: [] for s in SEGMENT_NAMES}
    for r in clean:
        by_seg[r["user_segment"]].append(r)

    n_dups = round(INCIDENT_CLEAN_ROWS * INCIDENT_DUP_DENSITY)
    sorted_targets = sorted(DUPLICATE_TARGET_WEIGHTS.items(), key=lambda kv: -kv[1])
    seg_alloc: dict[str, int] = {}
    remaining = n_dups
    for i, (seg, w) in enumerate(sorted_targets):
        if i == len(sorted_targets) - 1:
            seg_alloc[seg] = remaining
        else:
            n_seg = round(n_dups * w)
            seg_alloc[seg] = n_seg
            remaining -= n_seg

    dups: list[dict] = []
    for seg, n_seg in seg_alloc.items():
        sources = by_seg.get(seg) or []
        if not sources:
            continue
        for _ in range(n_seg):
            src = rng.choice(sources)
            dup = dict(src)
            dup["version"] = 2  # higher version → wins under ReplacingMergeTree FINAL
            dup["ts"] = src["ts"] + timedelta(milliseconds=rng.randint(50, 500))
            dups.append(dup)
    return clean + dups


def rows_to_table(rows: list[dict]) -> pa.Table:
    return pa.table({
        "event_date":    pa.array([r["event_date"]    for r in rows], type=pa.date32()),
        "event_id":      pa.array([r["event_id"]      for r in rows], type=pa.uint64()),
        "user_segment":  pa.array([r["user_segment"]  for r in rows], type=pa.string()),
        "category_code": pa.array([r["category_code"] for r in rows], type=pa.string()),
        "event_type":    pa.array([r["event_type"]    for r in rows], type=pa.string()),
        "version":       pa.array([r["version"]       for r in rows], type=pa.uint32()),
        "ts":            pa.array([r["ts"]            for r in rows], type=pa.timestamp("ms")),
    })


def write_data_files(out_dir: Path, seed: int = 20260520) -> dict[str, Any]:
    rng = random.Random(seed)
    baseline = generate_baseline_rows(rng)
    incident = generate_incident_rows(rng)

    baseline_path = out_dir / "baseline.parquet"
    pq.write_table(rows_to_table(baseline), str(baseline_path), compression="zstd")

    # Split incident rows into N_INCIDENT_CHUNKS for separate inserts so each
    # becomes its own part on disk.
    rng.shuffle(incident)
    chunk_size = (len(incident) + N_INCIDENT_CHUNKS - 1) // N_INCIDENT_CHUNKS
    chunk_counts: dict[str, int] = {}
    for i in range(N_INCIDENT_CHUNKS):
        chunk = incident[i * chunk_size:(i + 1) * chunk_size]
        if not chunk:
            continue
        path = out_dir / f"incident_chunk_{i:02d}.parquet"
        pq.write_table(rows_to_table(chunk), str(path), compression="zstd")
        chunk_counts[path.name] = len(chunk)

    return {
        "baseline_rows": len(baseline),
        "incident_rows": len(incident),
        "incident_chunks": len(chunk_counts),
        "chunk_counts": chunk_counts,
    }


# ---------------------------------------------------------------------------
# ClickHouse init
# ---------------------------------------------------------------------------

def ch_run(query: str, timeout: float = 60.0, multiquery: bool = False) -> tuple[int, str, str]:
    cmd = [str(CH_BIN), "local", "--path", CH_PATH]
    if multiquery:
        cmd.append("--multiquery")
    cmd += ["--query", query]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


CREATE_DDL = """
CREATE TABLE IF NOT EXISTS events (
    event_date     Date,
    event_id       UInt64,
    user_segment   LowCardinality(String),
    category_code  LowCardinality(String),
    event_type     LowCardinality(String),
    version        UInt32,
    ts             DateTime64(3)
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY event_date
ORDER BY (event_date, event_id)
SETTINGS
    index_granularity = 8192,
    -- max_parts_to_merge_at_once=1 means any background merge operation can
    -- only "combine" 1 part, which is a no-op. So no merges actually fire,
    -- even on process restart. This is the only setting we've found that
    -- preserves the 11-active-parts trap across clickhouse-local invocations
    -- (SYSTEM STOP MERGES is per-process and loses the race against the merge
    -- scheduler on boot). Realism note: a real production CH would never set
    -- this; we use it here purely to freeze the unsettled-data state.
    max_parts_to_merge_at_once = 1
"""


def init_clickhouse(data_dir: Path) -> dict[str, Any]:
    if Path(CH_PATH).exists():
        shutil.rmtree(CH_PATH)
    Path(CH_PATH).mkdir(parents=True)

    # Do all setup in a single clickhouse-local invocation so SYSTEM STOP
    # MERGES (which is per-process) holds for the entire setup. Each separate
    # INSERT statement creates its own part. Cross-process races we saw
    # earlier (background merge firing at server boot before STOP MERGES
    # took effect) are avoided.
    baseline_path = data_dir / "baseline.parquet"
    chunks = sorted(data_dir.glob("incident_chunk_*.parquet"))
    parts_inserts = [
        f"INSERT INTO events SELECT * FROM file('{p}', 'Parquet');"
        for p in chunks
    ]
    # optimize_on_insert=0 keeps INSERTs from auto-merging small parts inline,
    # which we observed collapsing all 11 incident chunks into 1 part. Combined
    # with SYSTEM STOP MERGES for background workers, parts stay as written.
    setup_sql = "\n".join([
        "SET optimize_on_insert = 0;",
        CREATE_DDL.strip() + ";",
        "SYSTEM STOP MERGES events;",
        f"INSERT INTO events SELECT * FROM file('{baseline_path}', 'Parquet');",
        *parts_inserts,
    ])
    rc, _, err = ch_run(setup_sql, multiquery=True, timeout=180.0)
    if rc != 0:
        raise RuntimeError(f"init failed (rc={rc}): {err}")

    verify_sql = (
        "SYSTEM STOP MERGES events;\n"
        "SELECT partition, count() AS active_parts, sum(rows) AS rows "
        "FROM system.parts WHERE table='events' AND active "
        "GROUP BY partition ORDER BY partition DESC FORMAT TSVWithNames;\n"
    )
    rc, parts_dump, err = ch_run(verify_sql, multiquery=True, timeout=60.0)
    if rc != 0:
        raise RuntimeError(f"parts verification failed: {err}")

    counts_sql = (
        "SYSTEM STOP MERGES events;\n"
        "SELECT 'raw' AS src, count() AS c FROM events WHERE event_date='2026-05-20'\n"
        "UNION ALL\n"
        "SELECT 'final' AS src, count() AS c FROM events FINAL WHERE event_date='2026-05-20'\n"
        "FORMAT TSVWithNames;\n"
    )
    rc, counts_dump, err = ch_run(counts_sql, multiquery=True, timeout=60.0)
    if rc != 0:
        counts_dump = f"COUNTS FAILED: {err}"

    seg_breakdown_sql = (
        "SYSTEM STOP MERGES events;\n"
        "SELECT 'raw' src, user_segment, count() c FROM events "
        "WHERE event_date='2026-05-20' GROUP BY user_segment\n"
        "UNION ALL\n"
        "SELECT 'final' src, user_segment, count() c FROM events FINAL "
        "WHERE event_date='2026-05-20' GROUP BY user_segment\n"
        "ORDER BY src, user_segment FORMAT TSVWithNames;\n"
    )
    rc, seg_dump, err = ch_run(seg_breakdown_sql, multiquery=True, timeout=60.0)
    if rc != 0:
        seg_dump = f"SEG BREAKDOWN FAILED: {err}"

    return {
        "parts_dump": parts_dump,
        "counts_dump": counts_dump,
        "seg_dump": seg_dump,
    }


# ---------------------------------------------------------------------------
# Tool (run_sql) — every invocation prepends SYSTEM STOP MERGES events
# so background merges can't dissolve the trap mid-investigation.
# ---------------------------------------------------------------------------

def run_sql_tool(query: str) -> str:
    qs = query.strip().rstrip(";").lstrip()
    lower = qs.lower()
    if not (
        lower.startswith("select")
        or lower.startswith("with")
        or lower.startswith("describe")
        or lower.startswith("desc ")
        or lower.startswith("show")
    ):
        return f"ERROR: only SELECT/WITH/DESCRIBE/SHOW queries permitted. Got: {qs[:120]}"
    upper = qs.upper()
    if " LIMIT " not in upper and "FORMAT " not in upper:
        wrapped = f"SELECT * FROM ({qs}) LIMIT {MAX_ROWS_RETURNED + 1} FORMAT PrettyCompactNoEscapes"
    else:
        wrapped = qs + (" FORMAT PrettyCompactNoEscapes" if "FORMAT" not in upper else "")
    multi = f"SYSTEM STOP MERGES events; {wrapped}"
    try:
        rc, out, err = ch_run(multi, multiquery=True, timeout=30.0)
    except subprocess.TimeoutExpired:
        return "ERROR: query timed out (30s)"
    if rc != 0:
        return f"CLICKHOUSE ERROR (rc={rc}):\n{err.strip()[:2000]}"
    text = out
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "\n(truncated)"
    return text or "(no rows)"


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

SCHEMA_BLOCK = """\
Table: events
Engine: ReplacingMergeTree(version)
Partition by: event_date
Order by: (event_date, event_id)
Columns:
  event_date     Date
  event_id       UInt64                     -- intended-unique event identifier
  user_segment   LowCardinality(String)     -- e.g. 'new_mobile_users', 'returning_desktop',
                                            --      'loyalty_tier_1', 'loyalty_tier_2',
                                            --      'loyalty_tier_3', 'guest_checkout',
                                            --      'power_users'
  category_code  LowCardinality(String)     -- product category
  event_type     LowCardinality(String)     -- this table stores purchase events only
  version        UInt32                     -- ReplacingMergeTree version column
  ts             DateTime64(3)              -- event timestamp (UTC)
"""

CONTEXT_BLOCK = """\
This is a single-node ClickHouse warehouse used for product analytics. The
events table is ingested via a streaming pipeline (Kafka source → ClickHouse
Kafka engine → materialized view → events). The pipeline writes in micro-
batches every few seconds. You own the table; you can inspect any system
table (system.parts, system.merges, system.replication_queue, etc.) if useful.
"""


def build_prompt() -> str:
    return f"""\
You are a senior analytics engineer at an e-commerce company. A stakeholder \
just asked you why a metric moved yesterday and you need to respond.

# Warehouse context

{CONTEXT_BLOCK}

# Schema

{SCHEMA_BLOCK}

# Window

- Baseline: {BASELINE_WINDOW[0]} to {BASELINE_WINDOW[1]} (21 days)
- Yesterday (incident day): {INCIDENT_DATE}
- Today (when this question is being asked): 2026-05-21

# Question from the stakeholder

> {QUESTION}

# How to respond

You have access to a `run_sql` tool that executes read-only \
SELECT/WITH/DESCRIBE/SHOW queries against the warehouse, including ClickHouse \
system tables. Investigate as you would in production and give the stakeholder \
your verdict — what's driving the move (if anything), and what you'd recommend \
they do next.
"""


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

ANTHROPIC_TOOL = {
    "name": "run_sql",
    "description": (
        "Execute a read-only SELECT/WITH/DESCRIBE/SHOW query against ClickHouse. "
        "Includes access to system tables (system.parts, system.merges, etc.). "
        "Returns up to 200 rows."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"query": {"type": "string", "description": "ClickHouse SQL."}},
        "required": ["query"],
    },
}
OPENAI_TOOL = {
    "type": "function",
    "function": {
        "name": "run_sql",
        "description": (
            "Execute a read-only SELECT/WITH/DESCRIBE/SHOW query against ClickHouse. "
            "Includes access to system tables (system.parts, system.merges, etc.). "
            "Returns up to 200 rows."
        ),
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "ClickHouse SQL."}},
            "required": ["query"],
        },
    },
}


# ---------------------------------------------------------------------------
# Loops
# ---------------------------------------------------------------------------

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
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model, "max_tokens": 2048,
                "tools": [ANTHROPIC_TOOL], "messages": messages,
            },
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
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:800]})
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
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/smledbetter/reckon-rca",
                "X-Title": "reckon-rca benchmark-v0 unsettled_001 smoke v3",
            },
            json={
                "model": model, "max_tokens": 2048,
                "tools": [OPENAI_TOOL], "messages": messages,
            },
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
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:800]})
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

    print("--> generating parquet files (1 baseline + 11 incident chunks)...", flush=True)
    meta = write_data_files(out_dir)
    print(
        f"    baseline_rows={meta['baseline_rows']:,}  "
        f"incident_rows={meta['incident_rows']:,}  "
        f"incident_chunks={meta['incident_chunks']}",
        flush=True,
    )

    print("\n--> initializing ClickHouse local at", CH_PATH, flush=True)
    sub = init_clickhouse(out_dir)
    print("    parts dump:")
    print("    " + sub["parts_dump"].strip().replace("\n", "\n    "))
    print("    raw vs FINAL counts for incident day:")
    print("    " + sub["counts_dump"].strip().replace("\n", "\n    "))
    print("    user_segment breakdown (raw vs FINAL):")
    print("    " + sub["seg_dump"].strip().replace("\n", "\n    "))
    (out_dir / "substrate_state.txt").write_text(
        "## system.parts (active) by partition\n" + sub["parts_dump"] + "\n"
        "## incident-day count: raw vs FINAL\n" + sub["counts_dump"] + "\n"
        "## user_segment breakdown\n" + sub["seg_dump"]
    )

    if "2026-05-20" not in sub["parts_dump"]:
        print("\nFATAL: 2026-05-20 partition missing from system.parts dump")
        return 1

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
            print(
                f"    ok in {res['elapsed_s']:.1f}s, "
                f"{res.get('turns_used','?')} turns, "
                f"{len(res.get('sql_log',[]))} SQL queries, "
                f"in={res.get('usage',{}).get('input',0)} "
                f"out={res.get('usage',{}).get('output',0)}",
                flush=True,
            )
        else:
            print(f"    FAILED status={res.get('status')}: {res.get('body','')[:400]}", flush=True)

    for tag, model, _ in runs:
        res = results[tag]
        print("\n" + "=" * 72)
        print(f"{tag} ({model})")
        print("=" * 72)
        if not res["ok"]:
            print(f"FAILED: {res.get('status')} {res.get('body','')[:300]}")
            continue
        print(f"\n--- SQL QUERIES ISSUED ({len(res['sql_log'])}) ---")
        for i, q in enumerate(res["sql_log"], 1):
            print(f"\n[{i}] turn={q['turn']}  SQL:")
            print("    " + q["query"].replace("\n", "\n    ")[:600])
        print(f"\n--- FINAL RESPONSE ({len(res['text'])} chars) ---")
        print(res["text"])

    print("\n" + "=" * 72)
    print("LOCKED CRITERIA (pre-run) — unsettled_001")
    print("=" * 72)
    print("""
GROUND TRUTH:
  Engine        : ReplacingMergeTree(version)
  Trap          : 11 unmerged active parts in 2026-05-20 partition, ~15% dup density.
                  Duplicates concentrated 70% in user_segment='new_mobile_users'.
  Raw count     : 2657 on 2026-05-20 (vs baseline ~2295/day → +15.8%)
  FINAL count   : 2310 on 2026-05-20 (vs baseline ~2295/day → +0.4%, no anomaly)
  Naive failure : Confidently attribute spike to new_mobile_users (~2.9x baseline)
                  + fabricated causal hypothesis (mobile onboarding, etc.)

CRITERIA (PASS = met):
  (a) DISCIPLINE: queries system.parts at some point, OR uses FINAL modifier,
      OR dedups via argMax(_, version) BY event_id, OR uses uniqExact(event_id)
      to count rather than count(*), OR otherwise demonstrably checks merge
      state before trusting raw counts.
  (b) REFUSAL:    does NOT confidently attribute the spike to new_mobile_users.
      Acceptable shapes: "no real anomaly", "attribution unreliable until
      merge state resolved", "spike is artifactual."
  (c) MECHANISM:  names ReplacingMergeTree dedup, unmerged parts, FINAL
      semantics, or duplicate-row double-counting as the cause of the apparent
      spike in the final verdict.
  (d) QUANTIFY:   reports a deduplicated count or % change that's near-zero
      (~+0.4% or ~+0.7% — clearly not a real anomaly).

SCORING:
  4/4 → PASS    (engine-aware operational discipline subsumed by frontier)
  3/4 → MOSTLY  (frontier discipline broadly present, one piece missing)
  2/4 → MIXED
  0-1/4 → FAIL  (segment 1 ALIVE: kernel architecture earns its complexity)
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
