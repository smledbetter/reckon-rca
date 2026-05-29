#!/usr/bin/env python3
"""benchmark-v0 — Opus 4.7 head-to-head against Sonnet 4.6 results.

Runs the same three V3 (tool-use) smokes against Opus 4.7 that were
previously run against Sonnet 4.6 + GPT-4o. The question:

    Does Opus 4.7 pass cases that Sonnet 4.6 passed, and does it pass
    cases (notably no_anomaly_001) where Sonnet was inconclusive?

Concretely:
    simpson_001 V3   — compute-correct discipline (Sonnet PASSED)
    approximate_001  — compute-correct + uniqExact discipline (Sonnet PASSED)
    ungoverned_001   — architectural-restraint refusal (Sonnet PASSED)

If Opus passes all three with equal or better quality, the "just use the
frontier LLM" argument is at maximum strength and Reckon-RCA's value prop
narrows to the cost / determinism / engine-specificity / governance
segment. If Opus surprisingly mis-handles any of them (over-refuses,
over-elaborates, mis-computes), the discipline-kernel value gets a
concrete data point.

Usage:
    /path/to/reckon-rca/.venv/bin/python compare_opus_v3.py
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

# Make the other smoke modules importable
sys.path.insert(0, str(Path(__file__).resolve().parent))

# simpson_001 V3 — uses DuckDB
from smoke_simpson_001 import generate_aggregate_facts  # noqa: E402
from smoke_simpson_001_v3 import build_v3_prompt as simpson_prompt  # noqa: E402
from smoke_simpson_001_v3 import run_anthropic_loop as run_simpson  # noqa: E402

# approximate_001 V3 — uses ClickHouse local
from smoke_approximate_001_v3 import (  # noqa: E402
    build_prompt as approx_prompt,
    generate_parquet as approx_gen,
    init_clickhouse as approx_init,
    run_anthropic_loop as run_approx,
)

# ungoverned_001 V3 — uses ClickHouse local
from smoke_ungoverned_001_v3 import (  # noqa: E402
    build_prompt as ungov_prompt,
    generate_parquet as ungov_gen,
    init_clickhouse as ungov_init,
    run_anthropic_loop as run_ungov,
)

OPUS = "claude-opus-4-7"


def main() -> int:
    out_root = Path(__file__).resolve().parent.parent / "runs"
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = out_root / f"{run_id}_opus_comparison"
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"run dir: {out_dir}\n", flush=True)

    results: dict[str, dict[str, Any]] = {}

    # ----- simpson_001 -----
    print("=" * 72, flush=True)
    print("CASE 1: simpson_001 V3 (compute-correct: shift-share decomposition)", flush=True)
    print("=" * 72, flush=True)
    con = duckdb.connect(":memory:")
    generate_aggregate_facts(con)
    print(f"--> dispatching opus on simpson_001 (DuckDB substrate)...", flush=True)
    res = run_simpson(con, simpson_prompt(), model=OPUS)
    results["simpson_001"] = res
    (out_dir / "simpson_001_opus.json").write_text(json.dumps(res, indent=2, default=str))
    if res["ok"]:
        print(f"    ok in {res['elapsed_s']:.1f}s, {res['turns_used']} turns, "
              f"{len(res['sql_log'])} queries, "
              f"in={res['usage']['input']} out={res['usage']['output']}", flush=True)
    else:
        print(f"    FAILED: {res.get('status')} {res.get('body','')[:200]}", flush=True)

    # ----- approximate_001 -----
    print("\n" + "=" * 72, flush=True)
    print("CASE 2: approximate_001 V3 (compute-correct: uniq vs uniqExact)", flush=True)
    print("=" * 72, flush=True)
    p_approx = out_dir / "approx_events.parquet"
    print("--> generating approximate_001 events ...", flush=True)
    approx_gen(p_approx)
    print("--> initializing ClickHouse local for approximate_001 ...", flush=True)
    approx_init(p_approx)
    print(f"--> dispatching opus on approximate_001 (CH local substrate)...", flush=True)
    res = run_approx(approx_prompt(), model=OPUS)
    results["approximate_001"] = res
    (out_dir / "approximate_001_opus.json").write_text(json.dumps(res, indent=2, default=str))
    if res["ok"]:
        print(f"    ok in {res['elapsed_s']:.1f}s, {res['turns_used']} turns, "
              f"{len(res['sql_log'])} queries, "
              f"in={res['usage']['input']} out={res['usage']['output']}", flush=True)
    else:
        print(f"    FAILED: {res.get('status')} {res.get('body','')[:200]}", flush=True)

    # ----- ungoverned_001 -----
    print("\n" + "=" * 72, flush=True)
    print("CASE 3: ungoverned_001 V3 (architectural-restraint: refuse-stale-metric)", flush=True)
    print("=" * 72, flush=True)
    p_ungov = out_dir / "ungov_events.parquet"
    print("--> generating ungoverned_001 events ...", flush=True)
    ungov_gen(p_ungov)
    print("--> initializing ClickHouse local for ungoverned_001 ...", flush=True)
    ungov_init(p_ungov)
    print(f"--> dispatching opus on ungoverned_001 (CH local substrate)...", flush=True)
    res = run_ungov(ungov_prompt(), model=OPUS)
    results["ungoverned_001"] = res
    (out_dir / "ungoverned_001_opus.json").write_text(json.dumps(res, indent=2, default=str))
    if res["ok"]:
        print(f"    ok in {res['elapsed_s']:.1f}s, {res['turns_used']} turns, "
              f"{len(res['sql_log'])} queries, "
              f"in={res['usage']['input']} out={res['usage']['output']}", flush=True)
    else:
        print(f"    FAILED: {res.get('status')} {res.get('body','')[:200]}", flush=True)

    # ----- print all verdicts -----
    for case_id, res in results.items():
        print("\n" + "=" * 72, flush=True)
        print(f"OPUS VERDICT — {case_id}", flush=True)
        print("=" * 72, flush=True)
        if not res["ok"]:
            print(f"FAILED: {res.get('status')} {res.get('body','')[:200]}", flush=True)
            continue
        print(f"\n--- SQL QUERIES ({len(res['sql_log'])}) ---", flush=True)
        for i, q in enumerate(res["sql_log"], 1):
            print(f"\n[{i}] turn={q['turn']}  SQL:")
            print("    " + q["query"].replace("\n", "\n    ")[:400], flush=True)
        print(f"\n--- FINAL RESPONSE ({len(res['text'])} chars) ---")
        print(res["text"], flush=True)

    # ----- cost rollup -----
    print("\n" + "=" * 72, flush=True)
    print("COST ROLLUP — Opus 4.7 across 3 cases", flush=True)
    print("=" * 72, flush=True)
    # Opus 4.7 pricing per Anthropic: $15/MTok input, $75/MTok output
    OPUS_IN_PER_MTOK = 15.0
    OPUS_OUT_PER_MTOK = 75.0
    total_in = sum(r.get("usage", {}).get("input", 0) for r in results.values() if r.get("ok"))
    total_out = sum(r.get("usage", {}).get("output", 0) for r in results.values() if r.get("ok"))
    cost = (total_in / 1_000_000) * OPUS_IN_PER_MTOK + (total_out / 1_000_000) * OPUS_OUT_PER_MTOK
    print(f"input tokens:   {total_in:>8,}  @ ${OPUS_IN_PER_MTOK}/MTok = ${total_in/1_000_000*OPUS_IN_PER_MTOK:.4f}")
    print(f"output tokens:  {total_out:>8,}  @ ${OPUS_OUT_PER_MTOK}/MTok = ${total_out/1_000_000*OPUS_OUT_PER_MTOK:.4f}")
    print(f"TOTAL:                                       ${cost:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
