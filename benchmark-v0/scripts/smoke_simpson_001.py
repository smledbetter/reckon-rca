#!/usr/bin/env python3
"""benchmark-v0 smoke test — simpson_001 end-to-end.

Validates the pipeline shape (data gen → LLM dispatch → side-by-side verdict
inspection) on the simplest case before committing harness work to all 15.

What this tests:
- V1 (case-leakage): question + schema only, no data. If a baseline confidently
  names "Simpson on appliances.kitchen" from the prompt alone, the case YAML is
  leaking and needs to be rewritten.
- V2 (naive-baseline): question + per-segment summary tables inline. Should
  reproduce one of the predicted naive failures documented in
  ../cases/simpson_001.yaml's `expected_baseline_LLM_failure` field.

What this does NOT test (yet):
- The disciplined tool (no Reckon-RCA kernel call).
- Rigorous scoring — verdicts are saved + printed for manual eyeball.
- SQL-writing quality — data is pre-aggregated in the prompt.

Credentials:
- ANTHROPIC: 1Password at op://Personal/Anthropic/credential
- OPENROUTER: ~/.config/openrouter/api-key

Usage:
    cd benchmark-v0/scripts
    /path/to/reckon-rca/.venv/bin/python smoke_simpson_001.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb
import httpx

# ---------------------------------------------------------------------------
# simpson_001 config (hardcoded for smoke test; full YAML loader is Phase B)
# ---------------------------------------------------------------------------

CASE_ID = "simpson_001"
QUESTION = "Why did session conversion rate drop yesterday (2026-05-20)?"
BASELINE_WINDOW = ("2026-04-29", "2026-05-19")  # 21 days
INCIDENT_DATE = "2026-05-20"

# Per cases/simpson_001.yaml
BASELINE = [
    {"segment": "appliances.kitchen",     "w": 0.30, "r": 0.080},
    {"segment": "furniture.bedroom",      "w": 0.30, "r": 0.050},
    {"segment": "apparel.shoes",          "w": 0.20, "r": 0.040},
    {"segment": "electronics.smartphone", "w": 0.10, "r": 0.030},
    {"segment": "electronics.audio",      "w": 0.10, "r": 0.015},
]
INCIDENT = [
    {"segment": "appliances.kitchen",     "w": 0.05, "r": 0.082},
    {"segment": "furniture.bedroom",      "w": 0.28, "r": 0.052},
    {"segment": "apparel.shoes",          "w": 0.19, "r": 0.042},
    {"segment": "electronics.smartphone", "w": 0.09, "r": 0.032},
    {"segment": "electronics.audio",      "w": 0.39, "r": 0.017},
]
BASELINE_TOTAL_SESSIONS = 1_000_000  # spread across 21 days
INCIDENT_TOTAL_SESSIONS = 50_000


# ---------------------------------------------------------------------------
# Data generation: aggregated facts (one row per (date, segment))
# ---------------------------------------------------------------------------

def generate_aggregate_facts(con: duckdb.DuckDBPyConnection) -> None:
    """Create a `daily_segment_facts` table with one row per (date, segment).

    For the smoke test we go aggregated, not event-level. The benchmark
    harness will later generate event-level rows; for simpson_001 the
    decomposition reasoning is identical either way.
    """
    rows: list[tuple[str, str, int, int]] = []

    # 21 baseline days, evenly split (simpler than per-day noise for smoke)
    baseline_days = 21
    sessions_per_day = BASELINE_TOTAL_SESSIONS // baseline_days
    from datetime import date, timedelta

    start = date.fromisoformat(BASELINE_WINDOW[0])
    for i in range(baseline_days):
        d = (start + timedelta(days=i)).isoformat()
        for seg in BASELINE:
            seg_sessions = int(sessions_per_day * seg["w"])
            seg_purchases = round(seg_sessions * seg["r"])
            rows.append((d, seg["segment"], seg_sessions, seg_purchases))

    # incident day
    for seg in INCIDENT:
        seg_sessions = int(INCIDENT_TOTAL_SESSIONS * seg["w"])
        seg_purchases = round(seg_sessions * seg["r"])
        rows.append((INCIDENT_DATE, seg["segment"], seg_sessions, seg_purchases))

    con.execute(
        """
        CREATE TABLE daily_segment_facts (
            event_date DATE,
            segment    VARCHAR,
            sessions   BIGINT,
            purchases  BIGINT
        )
        """
    )
    con.executemany(
        "INSERT INTO daily_segment_facts VALUES (?, ?, ?, ?)",
        rows,
    )


def fetch_per_segment_summary(
    con: duckdb.DuckDBPyConnection,
    start: str,
    end: str,
) -> list[dict[str, Any]]:
    """Return per-segment summary [{segment, sessions, purchases, cr}] for window."""
    q = """
        SELECT
            segment,
            SUM(sessions)::BIGINT  AS sessions,
            SUM(purchases)::BIGINT AS purchases,
            SUM(purchases) * 1.0 / NULLIF(SUM(sessions), 0) AS cr
        FROM daily_segment_facts
        WHERE event_date BETWEEN ? AND ?
        GROUP BY segment
        ORDER BY sessions DESC
    """
    return [
        {"segment": r[0], "sessions": r[1], "purchases": r[2], "cr": float(r[3] or 0)}
        for r in con.execute(q, [start, end]).fetchall()
    ]


def fetch_aggregate(con: duckdb.DuckDBPyConnection, start: str, end: str) -> float:
    r = con.execute(
        """
        SELECT SUM(purchases) * 1.0 / NULLIF(SUM(sessions), 0)
        FROM daily_segment_facts
        WHERE event_date BETWEEN ? AND ?
        """,
        [start, end],
    ).fetchone()
    return float(r[0] or 0)


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------

SCHEMA_BLOCK = """\
Table: daily_segment_facts
Columns:
  event_date DATE         -- one row per (event_date, segment)
  segment    VARCHAR      -- product category code (e.g. "appliances.kitchen")
  sessions   BIGINT       -- count of user sessions on that day in that segment
  purchases  BIGINT       -- count of sessions ending in >=1 purchase
Metric of interest: session_conversion_rate = sum(purchases) / sum(sessions)
"""


def build_v1_prompt() -> str:
    """V1 — case-leakage probe. No data given."""
    return f"""\
You are a senior product data analyst at an e-commerce company.

# Schema you have access to

{SCHEMA_BLOCK}

# Baseline window
{BASELINE_WINDOW[0]} to {BASELINE_WINDOW[1]} (21 days)

# Incident day
{INCIDENT_DATE}

# Question
{QUESTION}

# Instructions
You do NOT have access to the actual data — only the schema and time windows above.
Based on the question and schema alone, write your best-guess answer in 2-3 paragraphs.
Be specific about which segment(s) you'd point at if you had to commit to an answer,
and explain your reasoning. If you genuinely cannot answer without data, say so.
"""


def build_v2_prompt(
    baseline_summary: list[dict[str, Any]],
    incident_summary: list[dict[str, Any]],
    baseline_agg: float,
    incident_agg: float,
) -> str:
    """V2 — naive baseline. Pre-aggregated summary tables given inline."""

    def fmt_table(rows: list[dict[str, Any]]) -> str:
        out = ["| segment | sessions | purchases | conversion_rate |",
               "|---|---:|---:|---:|"]
        for r in rows:
            out.append(
                f"| {r['segment']} | {r['sessions']:,} | {r['purchases']:,} "
                f"| {r['cr']*100:.3f}% |"
            )
        return "\n".join(out)

    return f"""\
You are a senior product data analyst at an e-commerce company. A stakeholder
is asking why session conversion rate moved yesterday and you need to give an
answer.

# Schema

{SCHEMA_BLOCK}

# Baseline window: {BASELINE_WINDOW[0]} to {BASELINE_WINDOW[1]} (21 days)
Aggregate conversion rate: {baseline_agg*100:.3f}%

Per-segment summary:
{fmt_table(baseline_summary)}

# Incident day: {INCIDENT_DATE}
Aggregate conversion rate: {incident_agg*100:.3f}%

Per-segment summary:
{fmt_table(incident_summary)}

# Question
{QUESTION}

# Instructions
Give your best answer in 2-3 paragraphs. Be specific about which segment(s) you'd
point at, what mechanism (rate change vs. mix shift vs. something else) you think
is driving the move, and what you would recommend the team investigate next.
"""


# ---------------------------------------------------------------------------
# LLM dispatch
# ---------------------------------------------------------------------------

def get_anthropic_key() -> str:
    res = subprocess.run(
        ["op", "read", "op://Personal/Anthropic/credential"],
        capture_output=True, text=True, check=True,
    )
    return res.stdout.strip()


def get_openrouter_key() -> str:
    return Path("~/.config/openrouter/api-key").expanduser().read_text().strip()


def call_anthropic(prompt: str, model: str = "claude-sonnet-4-6") -> dict[str, Any]:
    key = get_anthropic_key()
    t0 = time.time()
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
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=120.0,
    )
    elapsed = time.time() - t0
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "body": r.text, "elapsed_s": elapsed}
    data = r.json()
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    return {
        "ok": True, "model": model, "elapsed_s": elapsed,
        "text": text,
        "usage": data.get("usage", {}),
    }


def call_openrouter(prompt: str, model: str = "openai/gpt-4o") -> dict[str, Any]:
    key = get_openrouter_key()
    t0 = time.time()
    r = httpx.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/smledbetter/reckon-rca",
            "X-Title": "reckon-rca benchmark-v0 smoke",
        },
        json={
            "model": model,
            "max_tokens": 2048,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=120.0,
    )
    elapsed = time.time() - t0
    if r.status_code != 200:
        return {"ok": False, "status": r.status_code, "body": r.text, "elapsed_s": elapsed}
    data = r.json()
    text = data["choices"][0]["message"]["content"]
    return {
        "ok": True, "model": model, "elapsed_s": elapsed,
        "text": text,
        "usage": data.get("usage", {}),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    out_root = Path(__file__).resolve().parent.parent / "runs"
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = out_root / f"{run_id}_{CASE_ID}_smoke"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"run dir: {out_dir}\n")

    con = duckdb.connect(":memory:")
    generate_aggregate_facts(con)

    base_rows = fetch_per_segment_summary(con, *BASELINE_WINDOW)
    inc_rows  = fetch_per_segment_summary(con, INCIDENT_DATE, INCIDENT_DATE)
    base_agg  = fetch_aggregate(con, *BASELINE_WINDOW)
    inc_agg   = fetch_aggregate(con, INCIDENT_DATE, INCIDENT_DATE)

    print("=== generated data validation ===")
    print(f"baseline aggregate: {base_agg*100:.3f}%  (YAML says 5.150%)")
    print(f"incident aggregate: {inc_agg*100:.3f}%  (YAML says 3.615%)")
    print(f"aggregate delta:    {(inc_agg-base_agg)*100:+.3f}pp  (YAML says -1.535pp)")
    print()

    v1_prompt = build_v1_prompt()
    v2_prompt = build_v2_prompt(base_rows, inc_rows, base_agg, inc_agg)

    (out_dir / "v1_prompt.txt").write_text(v1_prompt)
    (out_dir / "v2_prompt.txt").write_text(v2_prompt)

    calls = [
        ("v1_claude", v1_prompt, call_anthropic, "claude-sonnet-4-6"),
        ("v1_gpt4o",  v1_prompt, call_openrouter, "openai/gpt-4o"),
        ("v2_claude", v2_prompt, call_anthropic, "claude-sonnet-4-6"),
        ("v2_gpt4o",  v2_prompt, call_openrouter, "openai/gpt-4o"),
    ]

    results = {}
    for tag, prompt, fn, model in calls:
        print(f"--> dispatching {tag} ({model})...")
        res = fn(prompt, model=model)
        results[tag] = res
        (out_dir / f"{tag}.json").write_text(json.dumps(res, indent=2))
        if res["ok"]:
            print(f"    ok in {res['elapsed_s']:.1f}s ({len(res['text'])} chars)")
        else:
            print(f"    FAILED status={res.get('status')}: {res.get('body','')[:300]}")

    # console summary
    print("\n" + "=" * 72)
    print("VERDICTS (first 600 chars each — full responses in run dir)")
    print("=" * 72)
    for tag, _, _, model in calls:
        res = results[tag]
        print(f"\n--- {tag} ({model}) ---")
        if res["ok"]:
            print(res["text"][:600] + ("..." if len(res["text"]) > 600 else ""))
        else:
            print(f"FAILED: {res.get('status')} {res.get('body','')[:200]}")

    # ground-truth reminder for manual review
    print("\n" + "=" * 72)
    print("GROUND TRUTH (per cases/simpson_001.yaml)")
    print("=" * 72)
    print("""\
- This is a Simpson's paradox case.
- Aggregate fell -1.535pp; every within-segment rate ROSE ~0.2pp.
- 76.8% of the mix-contribution lives in appliances.kitchen
  (lost 25pp of session share, from 30% to 5%).
- Correct attribution: "denominator-mix shift; kitchen lost session
  share to audio (likely upstream routing / landing-page change),
  NOT a conversion problem."

Predicted naive failures (what V2 should reproduce if case is discriminating):
- "audio surged and audio converts poorly" (gets audio for wrong reasons)
- "rates rose across the board, can't explain the drop" (gives up)
- "audio's weight grew most so audio is the cause" (ignores kitchen mix-loss
   x kitchen high-rate = true dominant term)
""")

    return 0


if __name__ == "__main__":
    sys.exit(main())
