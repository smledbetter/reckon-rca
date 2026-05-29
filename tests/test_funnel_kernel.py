"""FunnelKernel: multiplicative log-linear stage decomposition +
stage-cancellation flag."""

from __future__ import annotations

import math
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
from reckon_rca.kernel import FunnelKernel

# ---------------------------------------------------------------------------
# Fixture: a funnel-events table where each row carries booleans for
# view/cart/purchase so we can sum each stage's volume per day.
# ---------------------------------------------------------------------------


SPEC = WarehouseSpec(
    fact_table="funnel_events",
    time_column="event_date",
    dimensions=(DimensionDef(name="dummy", column="dummy_segment"),),
    metrics=(
        MetricDef(name="views",     aggregation_sql="SUM(viewed)"),
        MetricDef(name="carts",     aggregation_sql="SUM(added_to_cart)"),
        MetricDef(name="purchases", aggregation_sql="SUM(purchased)"),
    ),
    spec_version="funnel-v0",
)


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = duckdb.connect(":memory:")
    try:
        yield c
    finally:
        c.close()


def _emit_funnel_day(
    base: datetime,
    day_offset: int,
    views: int,
    cart_rate: float,
    purchase_rate_given_cart: float,
) -> list[dict]:
    rows = []
    carts = round(views * cart_rate)
    purchases = round(carts * purchase_rate_given_cart)
    for i in range(views):
        rows.append({
            "event_date": base + timedelta(days=day_offset, seconds=i),
            "dummy_segment": "x",
            "viewed": 1,
            "added_to_cart": 1 if i < carts else 0,
            "purchased": 1 if i < purchases else 0,
        })
    return rows


def test_funnel_log_decomposition_identity(conn: duckdb.DuckDBPyConnection) -> None:
    """Σ Δlog(stage_i) ≈ Δlog(funnel) — the multiplicative identity."""
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    rows += _emit_funnel_day(base, 0, 1000, cart_rate=0.30, purchase_rate_given_cart=0.20)
    rows += _emit_funnel_day(base, 5, 1000, cart_rate=0.20, purchase_rate_given_cart=0.10)

    register_table_from_records(conn, "funnel_events", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = FunnelKernel(adapter=adapter)

    result = kernel.rank(
        stage_metrics=["views", "carts", "purchases"],
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )

    sum_log_stages = sum(s.delta_log_rate for s in result.stages)
    delta_log_funnel = result.decomposition.delta_log_funnel
    assert abs(sum_log_stages - delta_log_funnel) < 1e-9, (
        f"log-additive identity broken: stages={sum_log_stages} "
        f"funnel={delta_log_funnel}"
    )


def test_stage_cancellation_flag_fires(conn: duckdb.DuckDBPyConnection) -> None:
    """Engineer a case where two stages move sharply in opposite directions
    and aggregate looks ~flat. Cancellation flag MUST fire.
    """
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    # Baseline: cart 0.30 × purchase 0.20 → 0.06 overall
    rows += _emit_funnel_day(base, 0, 1000, cart_rate=0.30, purchase_rate_given_cart=0.20)
    # Anomaly: cart up 50%, purchase down 33% → cart 0.45 × purchase 0.13 → 0.0585
    # Aggregate barely moves (-2.5%) but stages moved ~+40% / -45% in log space.
    rows += _emit_funnel_day(base, 5, 1000, cart_rate=0.45, purchase_rate_given_cart=0.13)

    register_table_from_records(conn, "funnel_events", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = FunnelKernel(adapter=adapter)

    result = kernel.rank(
        stage_metrics=["views", "carts", "purchases"],
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )

    decomp = result.decomposition
    # Aggregate funnel moved very little
    assert abs(decomp.delta_log_funnel) < 0.10
    # Sum of stage magnitudes is much larger
    assert decomp.sum_abs_stage_delta_log > 0.4
    # Cancellation ratio > 50% means most of the stage motion cancelled
    assert decomp.cancellation_ratio > 0.5
    assert decomp.stage_cancellation_flag is True


def test_no_cancellation_when_stages_align(conn: duckdb.DuckDBPyConnection) -> None:
    """Both stages move the same direction. Cancellation flag must NOT fire."""
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    rows += _emit_funnel_day(base, 0, 1000, cart_rate=0.30, purchase_rate_given_cart=0.20)
    # Both rates go DOWN by ~33%
    rows += _emit_funnel_day(base, 5, 1000, cart_rate=0.20, purchase_rate_given_cart=0.13)
    register_table_from_records(conn, "funnel_events", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = FunnelKernel(adapter=adapter)

    result = kernel.rank(
        stage_metrics=["views", "carts", "purchases"],
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )

    decomp = result.decomposition
    assert decomp.delta_log_funnel < 0  # funnel dropped
    assert all(s.delta_log_rate < 0 for s in result.stages)
    assert decomp.stage_cancellation_flag is False


def test_two_stage_funnel_works(conn: duckdb.DuckDBPyConnection) -> None:
    """Smallest valid funnel: just views → purchases (no intermediate)."""
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    rows += _emit_funnel_day(base, 0, 1000, cart_rate=1.0, purchase_rate_given_cart=0.06)
    rows += _emit_funnel_day(base, 5, 1000, cart_rate=1.0, purchase_rate_given_cart=0.05)
    register_table_from_records(conn, "funnel_events", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = FunnelKernel(adapter=adapter)

    result = kernel.rank(
        stage_metrics=["views", "purchases"],
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )

    assert len(result.stages) == 1
    assert result.stages[0].from_metric == "views"
    assert result.stages[0].to_metric == "purchases"
    # Funnel rate dropped from 6% → 5%; delta_log should be negative and
    # equal to the single stage delta_log.
    assert result.decomposition.delta_log_funnel < 0
    assert math.isclose(
        result.stages[0].delta_log_rate,
        result.decomposition.delta_log_funnel,
        rel_tol=1e-9,
    )


def test_funnel_raises_on_single_metric(conn: duckdb.DuckDBPyConnection) -> None:
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = FunnelKernel(adapter=adapter)
    with pytest.raises(ValueError, match="at least 2"):
        kernel.rank(
            stage_metrics=["views"],
            baseline_window=TimeWindow(
                start=datetime(2026, 5, 1), end=datetime(2026, 5, 2)
            ),
            anomaly_window=TimeWindow(
                start=datetime(2026, 5, 6), end=datetime(2026, 5, 7)
            ),
        )


def test_funnel_receipt_deterministic(conn: duckdb.DuckDBPyConnection) -> None:
    base = datetime(2026, 5, 1)
    rows: list[dict] = []
    rows += _emit_funnel_day(base, 0, 500, cart_rate=0.30, purchase_rate_given_cart=0.20)
    rows += _emit_funnel_day(base, 5, 500, cart_rate=0.25, purchase_rate_given_cart=0.18)
    register_table_from_records(conn, "funnel_events", rows)
    adapter = WarehouseAdapter(spec=SPEC, connection=conn)
    kernel = FunnelKernel(adapter=adapter)

    kw = dict(
        stage_metrics=["views", "carts", "purchases"],
        baseline_window=TimeWindow(start=base, end=base + timedelta(days=1)),
        anomaly_window=TimeWindow(
            start=base + timedelta(days=5), end=base + timedelta(days=6),
        ),
    )
    r1 = kernel.rank(**kw)
    r2 = kernel.rank(**kw)
    assert r1.receipt.outputs_hash == r2.receipt.outputs_hash
    assert r1.receipt.inputs_hash == r2.receipt.inputs_hash
