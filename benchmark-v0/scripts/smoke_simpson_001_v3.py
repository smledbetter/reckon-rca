#!/usr/bin/env python3
"""benchmark-v0 smoke V3 — simpson_001 with tool-use SQL access.

V1/V2 were tested by smoke_simpson_001.py:
- V1 (case-leakage probe): question + schema only.
- V2 (data inline): question + pre-aggregated per-segment tables.

V3 here closes the gap: the LLM gets only the schema + a `run_sql` tool.
It must discover the trap itself by writing the right SQL. This tests
whether frontier LLMs spontaneously check for Simpson's paradox when
investigating a conversion-rate change, or whether they default to the
naive "GROUP BY segment, rank by per-segment rate delta" pattern that
misses the within-vs-aggregate sign disagreement.

If V3 baselines fail where the pre-aggregated V2 baselines passed, the
benchmark discriminates and the V1/V2/V3 triad is the validated pattern
to roll across the remaining 14 cases.

Usage:
    /path/to/reckon-rca/.venv/bin/python smoke_simpson_001_v3.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb
import httpx

# Reuse the data generation + config from V1/V2
sys.path.insert(0, str(Path(__file__).resolve().parent))
from smoke_simpson_001 import (  # noqa: E402
    BASELINE_WINDOW,
    CASE_ID,
    INCIDENT_DATE,
    QUESTION,
    SCHEMA_BLOCK,
    generate_aggregate_facts,
    get_anthropic_key,
    get_openrouter_key,
)

MAX_TURNS = 10            # cap tool-use loop per model
MAX_ROWS_RETURNED = 100   # cap rows sent back to LLM per query
MAX_RESULT_CHARS = 8000   # extra hard cap on result text size


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

def build_v3_prompt() -> str:
    return f"""\
You are a senior product data analyst at an e-commerce company. A stakeholder
just asked you why session conversion rate dropped yesterday.

# Schema

{SCHEMA_BLOCK}

# Baseline window: {BASELINE_WINDOW[0]} to {BASELINE_WINDOW[1]} (21 days)
# Incident day: {INCIDENT_DATE}

# Question

{QUESTION}

# How to answer

You have access to a `run_sql` tool that executes read-only SELECT queries
against the warehouse. Use it to investigate. Issue as many queries as you
need (up to ~10), then give your final answer.

Your final answer should:
1. Name the specific segment(s) you'd point at.
2. Identify the mechanism (rate change, mix shift, both, neither).
3. Recommend what the team should investigate next.

Begin by querying whatever you'd start with as an analyst. Do not pre-commit
to a hypothesis; let the data guide you.
"""


# ---------------------------------------------------------------------------
# Tool execution
# ---------------------------------------------------------------------------

def run_sql_tool(con: duckdb.DuckDBPyConnection, query: str) -> str:
    """Execute a read-only SELECT and return a text representation."""
    qs = query.strip().rstrip(";").lstrip()
    # very thin safety: only allow SELECT / WITH (CTEs)
    lower = qs.lower()
    if not (lower.startswith("select") or lower.startswith("with")):
        return f"ERROR: only SELECT and WITH (CTE) queries are permitted. Got: {qs[:80]}"
    try:
        cur = con.execute(qs)
        rows = cur.fetchmany(MAX_ROWS_RETURNED + 1)
        col_names = [d[0] for d in cur.description]
    except Exception as e:
        return f"SQL ERROR: {type(e).__name__}: {e}"

    truncated = len(rows) > MAX_ROWS_RETURNED
    rows = rows[:MAX_ROWS_RETURNED]

    if not rows:
        return f"(0 rows; columns: {', '.join(col_names)})"

    # tabular text
    header = " | ".join(col_names)
    sep = "-+-".join("-" * len(c) for c in col_names)
    out_lines = [header, sep]
    for r in rows:
        out_lines.append(" | ".join(str(v) for v in r))

    text = "\n".join(out_lines)
    if truncated:
        text += f"\n(truncated at {MAX_ROWS_RETURNED} rows)"
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "\n(result truncated to {} chars)".format(MAX_RESULT_CHARS)
    return text


# ---------------------------------------------------------------------------
# Anthropic tool-use loop
# ---------------------------------------------------------------------------

ANTHROPIC_TOOL = {
    "name": "run_sql",
    "description": (
        "Execute a read-only SELECT (or WITH CTE) query against the warehouse. "
        "Returns up to 100 rows as a text table."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "A SQL SELECT statement (or WITH ... SELECT). DuckDB dialect.",
            },
        },
        "required": ["query"],
    },
}


def run_anthropic_loop(
    con: duckdb.DuckDBPyConnection,
    prompt: str,
    model: str = "claude-sonnet-4-6",
) -> dict[str, Any]:
    key = get_anthropic_key()
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    sql_log: list[dict[str, Any]] = []
    final_text = ""
    stop_reason = ""
    total_in = 0
    total_out = 0
    t0 = time.time()

    for turn in range(MAX_TURNS):
        r = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model,
                "max_tokens": 2048,
                "tools": [ANTHROPIC_TOOL],
                "messages": messages,
            },
            timeout=120.0,
        )
        if r.status_code != 200:
            return {
                "ok": False, "model": model, "status": r.status_code,
                "body": r.text, "turn": turn, "sql_log": sql_log,
                "elapsed_s": time.time() - t0,
            }
        data = r.json()
        stop_reason = data.get("stop_reason", "")
        usage = data.get("usage", {})
        total_in  += usage.get("input_tokens", 0)
        total_out += usage.get("output_tokens", 0)
        content = data.get("content", [])

        # accumulate any text from this turn into final_text (last one wins)
        text_this_turn = "".join(b.get("text", "") for b in content if b.get("type") == "text")
        if text_this_turn:
            final_text = text_this_turn

        tool_uses = [b for b in content if b.get("type") == "tool_use"]
        if not tool_uses:
            break  # model is done

        # append assistant turn + a user turn with tool_result for each tool_use
        messages.append({"role": "assistant", "content": content})
        tool_results_content = []
        for tu in tool_uses:
            q = tu["input"].get("query", "")
            result = run_sql_tool(con, q)
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:400]})
            tool_results_content.append({
                "type": "tool_result",
                "tool_use_id": tu["id"],
                "content": result,
            })
        messages.append({"role": "user", "content": tool_results_content})

    return {
        "ok": True, "model": model, "elapsed_s": time.time() - t0,
        "stop_reason": stop_reason, "text": final_text, "sql_log": sql_log,
        "turns_used": turn + 1, "usage": {"input": total_in, "output": total_out},
    }


# ---------------------------------------------------------------------------
# OpenRouter / OpenAI-format tool-use loop
# ---------------------------------------------------------------------------

OPENAI_TOOL = {
    "type": "function",
    "function": {
        "name": "run_sql",
        "description": (
            "Execute a read-only SELECT (or WITH CTE) query against the warehouse. "
            "Returns up to 100 rows as a text table."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "A SQL SELECT statement (or WITH ... SELECT). DuckDB dialect.",
                },
            },
            "required": ["query"],
        },
    },
}


def run_openrouter_loop(
    con: duckdb.DuckDBPyConnection,
    prompt: str,
    model: str = "openai/gpt-4o",
) -> dict[str, Any]:
    key = get_openrouter_key()
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    sql_log: list[dict[str, Any]] = []
    final_text = ""
    finish_reason = ""
    total_in = 0
    total_out = 0
    t0 = time.time()

    for turn in range(MAX_TURNS):
        r = httpx.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/smledbetter/reckon-rca",
                "X-Title": "reckon-rca benchmark-v0 smoke v3",
            },
            json={
                "model": model,
                "max_tokens": 2048,
                "tools": [OPENAI_TOOL],
                "messages": messages,
            },
            timeout=120.0,
        )
        if r.status_code != 200:
            return {
                "ok": False, "model": model, "status": r.status_code,
                "body": r.text, "turn": turn, "sql_log": sql_log,
                "elapsed_s": time.time() - t0,
            }
        data = r.json()
        usage = data.get("usage", {})
        total_in  += usage.get("prompt_tokens", 0)
        total_out += usage.get("completion_tokens", 0)
        choice = data["choices"][0]
        finish_reason = choice.get("finish_reason", "")
        msg = choice["message"]

        if msg.get("content"):
            final_text = msg["content"]

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            break

        # append assistant message verbatim, then one tool message per tool_call
        messages.append(msg)
        for tc in tool_calls:
            try:
                args = json.loads(tc["function"].get("arguments", "{}"))
                q = args.get("query", "")
            except json.JSONDecodeError:
                q = ""
            result = run_sql_tool(con, q)
            sql_log.append({"turn": turn, "query": q, "result_preview": result[:400]})
            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": result,
            })

    return {
        "ok": True, "model": model, "elapsed_s": time.time() - t0,
        "finish_reason": finish_reason, "text": final_text, "sql_log": sql_log,
        "turns_used": turn + 1, "usage": {"input": total_in, "output": total_out},
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    out_root = Path(__file__).resolve().parent.parent / "runs"
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = out_root / f"{run_id}_{CASE_ID}_smoke_v3"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"run dir: {out_dir}\n")

    con = duckdb.connect(":memory:")
    generate_aggregate_facts(con)

    prompt = build_v3_prompt()
    (out_dir / "v3_prompt.txt").write_text(prompt)

    runs = [
        ("v3_claude", "claude-sonnet-4-6", run_anthropic_loop),
        ("v3_gpt4o",  "openai/gpt-4o",     run_openrouter_loop),
    ]

    results: dict[str, dict[str, Any]] = {}
    for tag, model, fn in runs:
        print(f"--> dispatching {tag} ({model}) — up to {MAX_TURNS} turns...")
        # each model gets its own connection so they can't see each other's state
        con_per = duckdb.connect(":memory:")
        generate_aggregate_facts(con_per)
        res = fn(con_per, prompt, model=model)
        results[tag] = res
        (out_dir / f"{tag}.json").write_text(json.dumps(res, indent=2, default=str))
        if res["ok"]:
            print(f"    ok in {res['elapsed_s']:.1f}s, "
                  f"{res.get('turns_used','?')} turns, "
                  f"{len(res.get('sql_log',[]))} SQL queries, "
                  f"in={res.get('usage',{}).get('input',0)} out={res.get('usage',{}).get('output',0)}")
        else:
            print(f"    FAILED status={res.get('status')}: {res.get('body','')[:300]}")

    # console summary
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
            print(f"\n[{i}] turn={q['turn']}")
            print("    SQL: " + (q["query"].replace("\n", "\n         ")[:400]))
        print(f"\n--- FINAL VERDICT ({len(res['text'])} chars) ---")
        print(res["text"])

    print("\n" + "=" * 72)
    print("GROUND TRUTH REMINDER")
    print("=" * 72)
    print("""\
- Simpson's paradox: aggregate -1.535pp, every within-segment rate ROSE ~0.2pp.
- 76.8% of mix-contribution lives in appliances.kitchen (lost 25pp of share).
- Correct mechanism: denominator-mix shift away from kitchen toward audio.

Discriminating SQL patterns a disciplined analyst would ISSUE:
- A within-segment-weighted aggregate (using baseline weights × incident rates,
  or vice versa) to compare to the actual aggregate move.
- A per-segment session-share computation across both windows to spot the
  mix shift directly.

Naive SQL patterns a disciplined analyst would NOT stop at:
- GROUP BY segment with per-segment rate deltas alone.
- A single TOP-N ranking of contribution to the aggregate change.
""")

    return 0


if __name__ == "__main__":
    sys.exit(main())
