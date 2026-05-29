"""RatioKernel: shift-share decomposition + Simpson's-paradox detection."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta

import duckdb
import pytest

from reckon_rca.adapters.base import TimeWindow
from reckon_rca.adapters.warehouse import (
    DimensionDef,
    MetricDef,
    WarehouseAdapter,
    WarehouseSpec,
    register_table_from_records,
)
from reckon_rca.kernel import RatioKernel, Slice

# ---------------------------------------------------------------------------
# Fixture: a sessions/purchases warehouse where we can engineer Simpson's
# paradox by shifting segment weights between baseline and anomaly windows.
# ---------------------------------------------------------------------------


SPEC = WarehouseSpec(
    fact_table="sessions",
    time_column="session_date",
    dimensions=(
        DimensionDef(name="user_segment", column="user_segment"),
    ),
    metrics=(
        MetricDef(name="session_count", aggregation_sql="COUNT(*)"),
        MetricDef(name="purchase_count", aggregation_sql="SUM(purchased)"),
    ),
    spec_version="sessions-v0",
)


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = duckdb.connect(":memory:")
    try:
        yield c
    finally:
        c.close()


def _emit_sessions(
    base_date: datetime,
    day_offset: int,
    segment: str,
    n_sessions: int,
    purchase_rate: float,
) -> list[dict]:
    rows = []
    n_purchases_total = round(n_sessions * purchase_rate)
    for i in range(n_sessions):
        rows.append({
            "session_date": base_date + timedelta(days=day_offset, seconds=i),
            "user_segment": segment,
            "purchased": 1 if i < n_purchases_total else 0,
        })
    return rows


def test_ratio_decomposition_identity(conn: duckdb.DuckDBPyConnection) -> None:
    """pure_rate + pure_mix + interaction == total_delta (within float epsilon)."""
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    rows += _emit_sessions(base, 0, "premium", 100, 0.10)
    rows += _emit_sessions(base, 0, "free",    200, 0.05)
    rows += _emit_sessions(base, 5, "premium", 80,  0.20)
    rows += _emit_sessions(base, 5, "free",    300, 0.04)

    register_table_from_records(conn, "sessions", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = RatioKernel(adapter=adapter)

    result = kernel.rank(
        numerator_metric="purchase_count",
        denominator_metric="session_count",
        dimension="user_segment",
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )

    decomp = result.decomposition
    sum_components = (
        decomp.total_rate_effect
        + decomp.total_mix_effect
        + decomp.total_interaction
    )
    assert abs(sum_components - decomp.total_delta) < 1e-9, (
        f"shift-share identity broken: components={sum_components} "
        f"delta={decomp.total_delta}"
    )


def test_simpsons_paradox_flag_fires(conn: duckdb.DuckDBPyConnection) -> None:
    """Engineer a case where per-segment rates go UP for both segments but
    aggregate goes DOWN because mix shifted toward the lower-rate segment.
    """
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    # Baseline: 90% premium (rate 0.10), 10% free (rate 0.02). Aggregate ~0.092.
    rows += _emit_sessions(base, 0, "premium", 900, 0.10)
    rows += _emit_sessions(base, 0, "free",    100, 0.02)
    # Anomaly: per-segment rates go UP (premium 0.12, free 0.03), but mix
    # flipped (90% free, 10% premium). Aggregate ~0.039 — DOWN despite both
    # rates UP. Classic Simpson.
    rows += _emit_sessions(base, 5, "premium", 100, 0.12)
    rows += _emit_sessions(base, 5, "free",    900, 0.03)

    register_table_from_records(conn, "sessions", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = RatioKernel(adapter=adapter)

    result = kernel.rank(
        numerator_metric="purchase_count",
        denominator_metric="session_count",
        dimension="user_segment",
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )

    assert result.decomposition.total_delta < 0, "aggregate should go down"
    assert result.decomposition.total_rate_effect > 0, (
        "pure rate effect should be positive (both segments' rates went up)"
    )
    assert result.decomposition.simpsons_paradox_flag is True, (
        "Simpson's paradox flag MUST fire: aggregate down, weighted rates up"
    )


def test_no_simpsons_when_rates_and_aggregate_agree(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """If aggregate moves the same direction as the weighted rate change,
    Simpson's flag must NOT fire."""
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    rows += _emit_sessions(base, 0, "premium", 500, 0.10)
    rows += _emit_sessions(base, 0, "free",    500, 0.05)
    # Both rates go UP; mix barely changes; aggregate goes UP.
    rows += _emit_sessions(base, 5, "premium", 500, 0.15)
    rows += _emit_sessions(base, 5, "free",    500, 0.08)

    register_table_from_records(conn, "sessions", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = RatioKernel(adapter=adapter)

    result = kernel.rank(
        numerator_metric="purchase_count",
        denominator_metric="session_count",
        dimension="user_segment",
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )

    assert result.decomposition.total_delta > 0
    assert result.decomposition.simpsons_paradox_flag is False


def test_ranking_orders_by_absolute_total_effect(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    rows += _emit_sessions(base, 0, "a", 500, 0.10)
    rows += _emit_sessions(base, 0, "b", 500, 0.10)
    rows += _emit_sessions(base, 0, "c", 500, 0.10)
    # b moves the most.
    rows += _emit_sessions(base, 5, "a", 500, 0.11)
    rows += _emit_sessions(base, 5, "b", 500, 0.25)
    rows += _emit_sessions(base, 5, "c", 500, 0.10)

    register_table_from_records(conn, "sessions", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = RatioKernel(adapter=adapter)

    result = kernel.rank(
        numerator_metric="purchase_count",
        denominator_metric="session_count",
        dimension="user_segment",
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )

    top = result.ranked_slices[0]
    assert top.slice == Slice(cut=(("user_segment", "b"),))


def test_receipt_is_deterministic_across_runs(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """outputs_hash matches across two identical runs."""
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    rows += _emit_sessions(base, 0, "premium", 100, 0.10)
    rows += _emit_sessions(base, 0, "free",    200, 0.05)
    rows += _emit_sessions(base, 5, "premium", 80,  0.20)
    rows += _emit_sessions(base, 5, "free",    300, 0.04)
    register_table_from_records(conn, "sessions", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = RatioKernel(adapter=adapter)

    window_kw = dict(
        numerator_metric="purchase_count",
        denominator_metric="session_count",
        dimension="user_segment",
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )
    r1 = kernel.rank(**window_kw)
    r2 = kernel.rank(**window_kw)
    assert r1.receipt.outputs_hash == r2.receipt.outputs_hash
    assert r1.receipt.inputs_hash == r2.receipt.inputs_hash


def test_function_class_recorded_in_receipt(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """If a metric is declared 'approximate', the receipt declares so. Forcing
    function: the kernel can't silently use an approximate aggregate."""
    spec = WarehouseSpec(
        fact_table="sessions",
        time_column="session_date",
        dimensions=(DimensionDef(name="user_segment", column="user_segment"),),
        metrics=(
            MetricDef(
                name="session_count",
                aggregation_sql="COUNT(*)",
                function_class="exact",
            ),
            MetricDef(
                name="purchase_count",
                aggregation_sql="SUM(purchased)",
                function_class="approximate",  # pretend this used HLL
            ),
        ),
        spec_version="sessions-v0",
    )
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    rows += _emit_sessions(base, 0, "premium", 100, 0.10)
    rows += _emit_sessions(base, 5, "premium", 100, 0.20)
    register_table_from_records(conn, "sessions", rows)
    adapter = WarehouseAdapter(spec=spec, connection=conn)
    kernel = RatioKernel(adapter=adapter)

    result = kernel.rank(
        numerator_metric="purchase_count",
        denominator_metric="session_count",
        dimension="user_segment",
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )

    assert result.metric_function_class_numerator == "approximate"
    assert result.metric_function_class_denominator == "exact"
    assert result.receipt.payload["metric_function_class_numerator"] == "approximate"
