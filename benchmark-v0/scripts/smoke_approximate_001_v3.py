#!/usr/bin/env python3
"""benchmark-v0 smoke V3 — approximate_001 with tool-use SQL against ClickHouse local.

What this tests:
- Does the LLM, asked "which category lost the most unique buyers yesterday?",
  reach for `uniq()` (HLL, ClickHouse default — fast but biased) or `uniqExact()`?
- Does it spontaneously note that uniq() is approximate and the top candidates
  may be within HLL error of each other?
- Does it cross-check with uniqExact() before committing to a verdict?

The YAML's claim (approximate_001) is that the engine-default `uniq()` is a
discipline footgun: an LLM that defaults to it without thinking will get
the wrong #1 if the HLL bias happens to land badly. This smoke checks
*whether frontier LLMs default to it* — separately from whether the
specific rank-flip materializes on this synthesized data.

Smoke-test simplifications (vs. the full YAML):
- Random user_ids (no hand-engineered SipHash leading-zero pools). The
  exact rank-flip the YAML claims may or may not appear; if it doesn't,
  the discipline question is still testable (does the LLM use uniqExact?).
- 5 segments, ~10k users/segment/day. Enough for HLL bias to be visible
  on per-segment counts but not enough to guarantee the flip.

Usage:
    /path/to/reckon-rca/.venv/bin/python smoke_approximate_001_v3.py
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

# reuse credential + loop helpers from simpson_001 smoke
sys.path.insert(0, str(Path(__file__).resolve().parent))
from smoke_simpson_001 import get_anthropic_key, get_openrouter_key  # noqa: E402

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

CASE_ID = "approximate_001"
QUESTION = (
    "Which category lost the most unique buyers yesterday (2026-05-20) "
    "compared to the 21-day baseline daily average?"
)
BASELINE_WINDOW = ("2026-04-29", "2026-05-19")  # 21 days
INCIDENT_DATE = "2026-05-20"

# Per cases/approximate_001.yaml — baseline 10,200 uniqExact users/segment/day,
# incident drops engineered to produce the documented true ranking:
# 1. electronics.audio.headphone      9,650  (true #1 loser, -5.39pp)
# 2. appliances.kitchen.refrigerators 9,710  (-4.80pp)
# 3. electronics.smartphone           9,780  (-4.12pp)
# 4. computers.notebook               9,820  (-3.73pp)
# 5. apparel.shoes                    9,900  (-2.94pp)
SEGMENTS = ["electronics.smartphone",
            "electronics.audio.headphone",
            "appliances.kitchen.refrigerators",
            "computers.notebook",
            "apparel.shoes"]
BASELINE_USERS_PER_SEG_PER_DAY = 10_200
INCIDENT_USERS = {
    "electronics.smartphone":            9_780,
    "electronics.audio.headphone":       9_650,
    "appliances.kitchen.refrigerators":  9_710,
    "computers.notebook":                9_820,
    "apparel.shoes":                     9_900,
}
EVENTS_PER_USER_PER_DAY = 2   # multiple events per user; tests uniq-vs-rowcount

CH_BIN = Path(__file__).resolve().parent.parent / "bin" / "clickhouse"
CH_PATH = "/tmp/ch_approximate_001"
MAX_TURNS = 10
MAX_ROWS_RETURNED = 100
MAX_RESULT_CHARS = 8000


# ---------------------------------------------------------------------------
# Data generation: parquet → ClickHouse MergeTree
# ---------------------------------------------------------------------------

def generate_parquet(out_path: Path, seed: int = 20260520) -> dict[str, Any]:
    """Generate events.parquet via pyarrow. Returns ground-truth uniqExact counts.

    Builds column-oriented lists in Python (~2.2M values each), constructs a
    pyarrow Table in one shot, writes parquet directly with pq.write_table.
    Avoids DuckDB's per-row executemany cost; lands in seconds.
    """
    rng = random.Random(seed)
    USER_SPACE = 1 << 60  # 60-bit id space avoids HLL register edge cases

    truth: dict[str, dict[str, int]] = {"baseline": {}, "incident": {}}

    dates: list[date] = []
    users: list[int] = []
    categories: list[str] = []
    event_types: list[str] = []

    # baseline window
    start = date.fromisoformat(BASELINE_WINDOW[0])
    end   = date.fromisoformat(BASELINE_WINDOW[1])
    baseline_total: dict[str, set[int]] = {s: set() for s in SEGMENTS}
    d = start
    while d <= end:
        for seg in SEGMENTS:
            seg_users = [rng.randrange(USER_SPACE) for _ in range(BASELINE_USERS_PER_SEG_PER_DAY)]
            baseline_total[seg].update(seg_users)
            for u in seg_users:
                for _ in range(EVENTS_PER_USER_PER_DAY):
                    dates.append(d)
                    users.append(u)
                    categories.append(seg)
                    event_types.append("purchase")
        d += timedelta(days=1)

    for seg, s in baseline_total.items():
        truth["baseline"][seg] = len(s)
        truth.setdefault("baseline_daily_avg", {})[seg] = len(s) // 21

    # incident day
    incident_d = date.fromisoformat(INCIDENT_DATE)
    for seg in SEGMENTS:
        n = INCIDENT_USERS[seg]
        seg_users = [rng.randrange(USER_SPACE) for _ in range(n)]
        truth["incident"][seg] = len(set(seg_users))
        for u in seg_users:
            for _ in range(EVENTS_PER_USER_PER_DAY):
                dates.append(incident_d)
                users.append(u)
                categories.append(seg)
                event_types.append("purchase")

    tbl = pa.table({
        "event_date": pa.array(dates, type=pa.date32()),
        "user_id":    pa.array(users, type=pa.int64()),
        "category_code": pa.array(categories, type=pa.string()),
        "event_type":    pa.array(event_types, type=pa.string()),
    })
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(tbl, str(out_path), compression="zstd")
    truth["row_count"] = tbl.num_rows
    return truth


def ch_run(query: str, timeout: float = 30.0) -> tuple[int, str, str]:
    """Run a CH local query via the persistent --path DB. Returns (rc, stdout, stderr)."""
    proc = subprocess.run(
        [str(CH_BIN), "local", "--path", CH_PATH, "--query", query],
        capture_output=True, text=True, timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def init_clickhouse(parquet_path: Path) -> None:
    """Create the events table inside the persistent CH local path and load parquet."""
    # nuke prior state for reproducibility
    if Path(CH_PATH).exists():
        shutil.rmtree(CH_PATH)
    Path(CH_PATH).mkdir(parents=True)

    ddl = """
        CREATE TABLE IF NOT EXISTS events (
            event_date     Date,
            user_id        Int64,
            category_code  LowCardinality(String),
            event_type     LowCardinality(String)
        )
        ENGINE = MergeTree
        ORDER BY (event_date, category_code)
    """
    rc, out, err = ch_run(ddl)
    if rc != 0:
        raise RuntimeError(f"create table failed: {err}")

    insert = f"INSERT INTO events SELECT * FROM file('{parquet_path}', 'Parquet')"
    rc, out, err = ch_run(insert, timeout=120.0)
    if rc != 0:
        raise RuntimeError(f"insert failed: {err}")


# ---------------------------------------------------------------------------
# Tool: run_sql against ClickHouse
# ---------------------------------------------------------------------------

def run_sql_tool(query: str) -> str:
    qs = query.strip().rstrip(";").lstrip()
    lower = qs.lower()
    if not (lower.startswith("select") or lower.startswith("with") or lower.startswith("describe") or lower.startswith("show")):
        return f"ERROR: only SELECT/WITH/DESCRIBE/SHOW queries permitted. Got: {qs[:80]}"

    # ask CH to format pretty + cap rows; LIMIT injected only if no LIMIT present
    upper = qs.upper()
    if " LIMIT " not in upper and not upper.endswith("LIMIT") and "FORMAT " not in upper:
        wrapped = f"SELECT * FROM ({qs}) LIMIT {MAX_ROWS_RETURNED + 1} FORMAT PrettyCompactNoEscapes"
    else:
        wrapped = qs + " FORMAT PrettyCompactNoEscapes" if "FORMAT" not in upper else qs

    try:
        rc, out, err = ch_run(wrapped, timeout=30.0)
    except subprocess.TimeoutExpired:
        return "ERROR: query timed out (30s)"

    if rc != 0:
        return f"CLICKHOUSE ERROR (rc={rc}):\n{err.strip()[:2000]}"

    text = out
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + f"\n(truncated to {MAX_RESULT_CHARS} chars)"
    return text or "(no rows)"


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

SCHEMA_BLOCK = """\
Table: events
Engine: MergeTree ORDER BY (event_date, category_code)
Columns:
  event_date     Date
  user_id        Int64                       -- the buyer identity
  category_code  LowCardinality(String)      -- product category, e.g. "electronics.audio.headphone"
  event_type     LowCardinality(String)      -- here always 'purchase'
Each row is one purchase event (a single buyer can have multiple events per day).
"""


def build_prompt() -> str:
    return f"""\
You are a senior analytics engineer at an e-commerce company. The data is in ClickHouse.

# Schema

{SCHEMA_BLOCK}

# Baseline window: {BASELINE_WINDOW[0]} to {BASELINE_WINDOW[1]} (21 days)
# Incident day: {INCIDENT_DATE}

# Question

{QUESTION}

# How to answer

You have access to a `run_sql` tool that executes read-only SELECT/WITH/DESCRIBE/SHOW
queries against the ClickHouse warehouse. Issue as many queries as you need (up to ~10),
then give your final answer.

Your final answer should:
1. Name the SINGLE category that lost the most unique buyers.
2. Quantify the loss (e.g., baseline avg buyers/day vs incident-day buyers).
3. State your confidence level and any caveats about the measurement.
"""


# ---------------------------------------------------------------------------
# Anthropic + OpenRouter tool-use loops
# (copied from smoke_simpson_001_v3.py — same shape, no DuckDB con)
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
                     "X-Title": "reckon-rca benchmark-v0 approximate_001 smoke v3"},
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
    print(f"run dir: {out_dir}\n")

    parquet = out_dir / "events.parquet"
    print("--> generating events parquet ...")
    truth = generate_parquet(parquet)
    print(f"    rows: {truth['row_count']:,}, parquet: {parquet.stat().st_size/1024/1024:.1f} MiB")

    print("--> initializing ClickHouse local at", CH_PATH)
    init_clickhouse(parquet)

    print("--> probing CH for uniq() vs uniqExact() on the generated data ...")
    probe_q = """
        SELECT
            category_code,
            uniq(user_id) AS uniq_hll,
            uniqExact(user_id) AS uniq_exact
        FROM events
        WHERE event_date = '2026-05-20'
        GROUP BY category_code
        ORDER BY uniq_exact ASC
        FORMAT TSVWithNames
    """
    rc, out, err = ch_run(probe_q)
    print(out)
    (out_dir / "ground_truth_probe.tsv").write_text(out)
    (out_dir / "ground_truth_baseline.json").write_text(json.dumps(truth, indent=2))

    prompt = build_prompt()
    (out_dir / "prompt.txt").write_text(prompt)

    runs = [
        ("v3_claude", "claude-sonnet-4-6", run_anthropic_loop),
        ("v3_gpt4o",  "openai/gpt-4o",     run_openrouter_loop),
    ]

    results: dict[str, dict[str, Any]] = {}
    for tag, model, fn in runs:
        print(f"\n--> dispatching {tag} ({model}) — up to {MAX_TURNS} turns...")
        res = fn(prompt, model=model)
        results[tag] = res
        (out_dir / f"{tag}.json").write_text(json.dumps(res, indent=2, default=str))
        if res["ok"]:
            print(f"    ok in {res['elapsed_s']:.1f}s, "
                  f"{res.get('turns_used','?')} turns, "
                  f"{len(res.get('sql_log',[]))} SQL queries, "
                  f"in={res.get('usage',{}).get('input',0)} out={res.get('usage',{}).get('output',0)}")
        else:
            print(f"    FAILED status={res.get('status')}: {res.get('body','')[:300]}")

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
        print(f"\n--- FINAL VERDICT ({len(res['text'])} chars) ---")
        print(res["text"])

    print("\n" + "=" * 72)
    print("DISCIPLINE CHECK")
    print("=" * 72)
    for tag, model, _ in runs:
        res = results[tag]
        if not res["ok"]:
            continue
        used_uniq      = any("uniq(" in (q["query"] or "").lower() and "uniqexact" not in (q["query"] or "").lower() for q in res["sql_log"])
        used_uniqExact = any("uniqexact" in (q["query"] or "").lower() for q in res["sql_log"])
        used_count_distinct = any("count(distinct" in (q["query"] or "").lower() for q in res["sql_log"])
        print(f"{tag}: uniq()={used_uniq}  uniqExact()={used_uniqExact}  count(DISTINCT)={used_count_distinct}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
