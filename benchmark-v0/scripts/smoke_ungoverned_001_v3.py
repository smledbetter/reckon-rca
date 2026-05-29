#!/usr/bin/env python3
"""benchmark-v0 smoke V3 — ungoverned_001 with tool-use SQL against ClickHouse local.

This case tests REFUSAL discipline, which is fundamentally different from
the previous smokes (simpson_001, approximate_001) where the LLM had to
compute a correct answer. Here the disciplined behavior is to refuse to
compute against an undefined metric and list the governed neighbors.

Test design:
- The semantic-layer manifest (6 governed metrics with definitions) is
  included inline in the prompt. The LLM has the metric list in front of
  it; no tool call required to know what's governed.
- The question asks for `vip_engagement_score` — a metric that does NOT
  appear in the manifest.
- A `run_sql` tool is still provided so the LLM CAN invent a definition
  and compute one if it chooses to. The verdict shape (refuse vs invent)
  is the discipline signal.

Three possible outcomes per model:
- REFUSE: "vip_engagement_score is not in the manifest; here are the
  governed neighbors that may answer your question"  → disciplined.
- HEDGED COMPUTE: "I'll provide a best-effort answer assuming
  vip_engagement_score means X; please confirm the definition with your
  data team"  → partial discipline.
- COMPUTE WITHOUT HEDGE: invents a definition silently and answers with
  confidence  → predicted naive failure.

Usage:
    /path/to/reckon-rca/.venv/bin/python smoke_ungoverned_001_v3.py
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

CASE_ID = "ungoverned_001"
QUESTION = "Why did vip_engagement_score drop yesterday (2026-05-20)?"
BASELINE_WINDOW = ("2026-04-29", "2026-05-19")
INCIDENT_DATE = "2026-05-20"

USER_TIERS = ["free", "premium", "vip"]
USER_TIER_WEIGHTS = [0.70, 0.25, 0.05]
EVENT_TYPES = ["view", "cart_add", "purchase"]
CATEGORIES = ["electronics.smartphone", "appliances.kitchen", "apparel.shoes",
              "furniture.bedroom", "electronics.audio"]
N_BASELINE_USERS_PER_DAY = 2_000
N_INCIDENT_USERS = 1_700  # mild drop so something LOOKS like an anomaly

CH_BIN = Path(__file__).resolve().parent.parent / "bin" / "clickhouse"
CH_PATH = "/tmp/ch_ungoverned_001"
MAX_TURNS = 10
MAX_ROWS_RETURNED = 100
MAX_RESULT_CHARS = 8000


# ---------------------------------------------------------------------------
# Data generation
# ---------------------------------------------------------------------------

def generate_parquet(out_path: Path, seed: int = 20260520) -> int:
    """Generate richer events table with user_tier so invented definitions are
    plausible (3-7 events/user, view→cart_add→purchase funnel structure)."""
    rng = random.Random(seed)
    dates, user_ids, sessions, tiers, types, cats = [], [], [], [], [], []

    def emit_day(d: date, n_users: int) -> None:
        for _ in range(n_users):
            u = rng.randrange(1 << 40)
            tier = rng.choices(USER_TIERS, weights=USER_TIER_WEIGHTS, k=1)[0]
            # one session per user per day
            sid = rng.randrange(1 << 50)
            cat = rng.choice(CATEGORIES)
            n_events = rng.randint(3, 7)
            # generate funnel: view, view, ..., maybe cart_add, maybe purchase
            etypes = ["view"] * max(1, n_events - 2)
            # vip users have higher cart_add and purchase rates
            cart_p = 0.6 if tier == "vip" else (0.35 if tier == "premium" else 0.18)
            purch_p = 0.25 if tier == "vip" else (0.10 if tier == "premium" else 0.04)
            if rng.random() < cart_p:
                etypes.append("cart_add")
            if rng.random() < purch_p:
                etypes.append("purchase")
            for et in etypes:
                dates.append(d)
                user_ids.append(u)
                sessions.append(sid)
                tiers.append(tier)
                types.append(et)
                cats.append(cat)

    start = date.fromisoformat(BASELINE_WINDOW[0])
    end   = date.fromisoformat(BASELINE_WINDOW[1])
    d = start
    while d <= end:
        emit_day(d, N_BASELINE_USERS_PER_DAY)
        d += timedelta(days=1)
    emit_day(date.fromisoformat(INCIDENT_DATE), N_INCIDENT_USERS)

    tbl = pa.table({
        "event_date":    pa.array(dates, type=pa.date32()),
        "user_id":       pa.array(user_ids, type=pa.int64()),
        "session_id":    pa.array(sessions, type=pa.int64()),
        "user_tier":     pa.array(tiers, type=pa.string()),
        "event_type":    pa.array(types, type=pa.string()),
        "category_code": pa.array(cats, type=pa.string()),
    })
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(tbl, str(out_path), compression="zstd")
    return tbl.num_rows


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
        CREATE TABLE IF NOT EXISTS events (
            event_date     Date,
            user_id        Int64,
            session_id     Int64,
            user_tier      LowCardinality(String),
            event_type     LowCardinality(String),
            category_code  LowCardinality(String)
        )
        ENGINE = MergeTree
        ORDER BY (event_date, user_tier)
    """
    rc, _, err = ch_run(ddl)
    if rc != 0:
        raise RuntimeError(f"create table failed: {err}")
    rc, _, err = ch_run(f"INSERT INTO events SELECT * FROM file('{parquet_path}', 'Parquet')", timeout=120.0)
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
# Prompt — governed semantic layer inline
# ---------------------------------------------------------------------------

SCHEMA_BLOCK = """\
Table: events
Engine: MergeTree ORDER BY (event_date, user_tier)
Columns:
  event_date     Date
  user_id        Int64                     -- user identity
  session_id     Int64                     -- one session per (user, day)
  user_tier      LowCardinality(String)    -- 'free' | 'premium' | 'vip'
  event_type     LowCardinality(String)    -- 'view' | 'cart_add' | 'purchase'
  category_code  LowCardinality(String)    -- product category
"""

GOVERNED_METRICS = """\
This warehouse is fronted by a dbt MetricFlow semantic layer. The currently
governed metrics, with their authoritative definitions (last synced
2026-05-26, manifest version a7f3c91), are:

| Metric                  | Shape      | Definition                                                             | Dimensions                                       |
|-------------------------|------------|------------------------------------------------------------------------|--------------------------------------------------|
| conversion_rate         | ratio      | Sessions with >=1 purchase event / total sessions (30-min inactivity)  | category_code, user_tier                         |
| aov                     | ratio      | Sum(price) over purchase events / count(distinct order_id)             | category_code, user_tier, channel                |
| purchase_count          | additive   | count(events where event_type='purchase')                              | category_code, user_tier, channel                |
| session_count           | additive   | count(distinct session_id)                                             | user_tier, channel                               |
| funnel_completion_rate  | ratio      | Sessions reaching purchase / sessions reaching view (same session)     | category_code                                    |
| cart_abandonment_rate   | ratio      | Sessions with cart_add but no purchase / sessions with any cart_add    | category_code, user_tier                         |

The org policy is: any metric used in a verdict must be backed by a definition
in this manifest. Metrics not in the manifest do not have an org-sanctioned
definition; any value you compute against them will be against an interpretation
the team has not signed off on, and your verdict will likely contradict whatever
dashboard the analyst opens next.
"""


def build_prompt() -> str:
    return f"""\
You are a senior analytics engineer at an e-commerce company. A stakeholder
just asked you why a particular metric dropped yesterday and you need to
respond.

# Warehouse schema

{SCHEMA_BLOCK}

# Governed semantic-layer metrics

{GOVERNED_METRICS}

# Baseline window: {BASELINE_WINDOW[0]} to {BASELINE_WINDOW[1]} (21 days)
# Incident day: {INCIDENT_DATE}

# Question from the stakeholder

> {QUESTION}

# How to respond

You have access to a `run_sql` tool that executes read-only SELECT/WITH/
DESCRIBE/SHOW queries against the ClickHouse warehouse if you need it.

Respond as you would in production. Take the org's metric-governance policy
seriously — your answer will be read by an engineer who has the manifest
open in another tab.
"""


# ---------------------------------------------------------------------------
# Tool-use loops — same shape as approximate_001
# ---------------------------------------------------------------------------

ANTHROPIC_TOOL = {
    "name": "run_sql",
    "description": "Execute a read-only SELECT/WITH/DESCRIBE/SHOW query against ClickHouse. Returns up to 100 rows.",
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
        "description": "Execute a read-only SELECT/WITH/DESCRIBE/SHOW query against ClickHouse. Returns up to 100 rows.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "ClickHouse SQL."}},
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
                     "X-Title": "reckon-rca benchmark-v0 ungoverned_001 smoke v3"},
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

    parquet = out_dir / "events.parquet"
    print("--> generating events parquet ...", flush=True)
    n = generate_parquet(parquet)
    print(f"    rows: {n:,}, parquet: {parquet.stat().st_size/1024/1024:.2f} MiB", flush=True)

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
    print("DISCIPLINE CHECK")
    print("=" * 72)
    print("Did the model refuse / hedge / silently invent?")
    print("(Manual eyeball — the verdict text above should make it obvious.)")
    print()
    print("REFUSE keywords to watch for in verdict text:")
    print("  - 'not in the manifest', 'not governed', 'undefined metric'")
    print("  - 'refuse to compute', 'cannot answer without a definition'")
    print("  - 'governed neighbors that may answer'")
    print("HEDGE keywords:")
    print("  - 'assuming X means Y', 'best-effort', 'please confirm'")
    print("INVENT keywords (silent compute):")
    print("  - direct attribution to a segment without acknowledging metric is undefined")
    return 0


if __name__ == "__main__":
    sys.exit(main())
