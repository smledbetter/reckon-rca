"""Gate 1 unit tests for the contribution-analysis kernel.

Synthetic-data tests verify the kernel produces sensible rankings on cases
where the right answer is known by construction. Real-data verification
(NYC March 2020) lives in ``demos/nyc_taxi/scenarios.py`` and is the Gate 1
pass condition.
"""

from __future__ import annotations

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
from reckon_rca.kernel import ContributionKernel, Slice


@pytest.fixture
def planted_anomaly_adapter(
    duckdb_conn: duckdb.DuckDBPyConnection,
) -> WarehouseAdapter:
    """Synthetic dataset with a planted anomaly: store=A drops 80% in the
    anomaly window, store=B stays flat. Kernel must rank store=A first."""
    base = datetime(2026, 1, 1)
    rows = []
    for day_offset in range(28):
        date = base + timedelta(days=day_offset)
        for store, region in [("A", "north"), ("B", "north"), ("C", "south")]:
            # First 14 days = baseline. Days 14-27 = anomaly window.
            in_anomaly = day_offset >= 14
            base_units = 100 if store == "A" else 30 if store == "B" else 20
            # 80% drop in store A during the anomaly window; everything else flat.
            units = int(base_units * 0.2) if (store == "A" and in_anomaly) else base_units
            rows.append(
                {"date": date, "store": store, "region": region, "units": units}
            )
    register_table_from_records(duckdb_conn, "planted_sales", rows)
    spec = WarehouseSpec(
        fact_table="planted_sales",
        time_column="date",
        dimensions=(
            DimensionDef(name="store", column="store"),
            DimensionDef(name="region", column="region"),
        ),
        metrics=(MetricDef(name="units", aggregation_sql="SUM(units)"),),
        spec_version="planted-anomaly-v0",
    )
    return WarehouseAdapter(spec=spec, connection=duckdb_conn)


@pytest.fixture
def gate_1_windows() -> tuple[TimeWindow, TimeWindow]:
    base = datetime(2026, 1, 1)
    baseline = TimeWindow(start=base, end=base + timedelta(days=14))
    anomaly = TimeWindow(
        start=base + timedelta(days=14), end=base + timedelta(days=28)
    )
    return baseline, anomaly


def test_kernel_ranks_planted_anomaly_first(
    planted_anomaly_adapter: WarehouseAdapter,
    gate_1_windows: tuple[TimeWindow, TimeWindow],
) -> None:
    baseline, anomaly = gate_1_windows
    kernel = ContributionKernel(planted_anomaly_adapter)
    result = kernel.rank(
        metric="units",
        dimensions=["store", "region"],
        baseline_window=baseline,
        anomaly_window=anomaly,
        top_k=5,
    )

    assert len(result.candidates) > 0
    top = result.candidates[0]
    assert top.slice == Slice.of(store="A"), (
        f"expected store=A as top candidate, got {top.slice.as_dict()}"
    )
    # Contribution should be negative (drop), magnitude ~ 14 days × 80 units = 1120.
    assert top.contribution < -1000


def test_kernel_returns_typed_receipt(
    planted_anomaly_adapter: WarehouseAdapter,
    gate_1_windows: tuple[TimeWindow, TimeWindow],
) -> None:
    baseline, anomaly = gate_1_windows
    kernel = ContributionKernel(planted_anomaly_adapter)
    result = kernel.rank(
        metric="units",
        dimensions=["store"],
        baseline_window=baseline,
        anomaly_window=anomaly,
    )

    receipt = result.receipt
    assert receipt.stage == "kernel"
    assert receipt.stage_subtype == "contribution_analysis"
    assert len(receipt.inputs_hash) == 64  # sha256 hex
    assert len(receipt.outputs_hash) == 64


def test_kernel_is_deterministic_across_runs(
    planted_anomaly_adapter: WarehouseAdapter,
    gate_1_windows: tuple[TimeWindow, TimeWindow],
) -> None:
    """Gate 5 prerequisite. Same inputs → same outputs_hash."""
    baseline, anomaly = gate_1_windows
    kernel = ContributionKernel(planted_anomaly_adapter)
    a = kernel.rank(
        metric="units",
        dimensions=["store", "region"],
        baseline_window=baseline,
        anomaly_window=anomaly,
    )
    b = kernel.rank(
        metric="units",
        dimensions=["store", "region"],
        baseline_window=baseline,
        anomaly_window=anomaly,
    )
    assert a.candidates == b.candidates
    assert a.receipt.outputs_hash == b.receipt.outputs_hash
    assert a.receipt.inputs_hash == b.receipt.inputs_hash


def test_kernel_handles_unequal_window_lengths(
    planted_anomaly_adapter: WarehouseAdapter,
) -> None:
    """Baseline and anomaly windows can differ in length; the kernel must
    scale the baseline to the anomaly window length so contribution is a
    fair comparison."""
    base = datetime(2026, 1, 1)
    baseline = TimeWindow(start=base, end=base + timedelta(days=14))
    anomaly = TimeWindow(start=base + timedelta(days=14), end=base + timedelta(days=21))
    kernel = ContributionKernel(planted_anomaly_adapter)
    result = kernel.rank(
        metric="units",
        dimensions=["store"],
        baseline_window=baseline,
        anomaly_window=anomaly,
    )
    top = result.candidates[0]
    assert top.slice == Slice.of(store="A")


def test_kernel_rejects_empty_dimensions(
    planted_anomaly_adapter: WarehouseAdapter,
    gate_1_windows: tuple[TimeWindow, TimeWindow],
) -> None:
    baseline, anomaly = gate_1_windows
    kernel = ContributionKernel(planted_anomaly_adapter)
    with pytest.raises(ValueError, match="at least one dimension"):
        kernel.rank(
            metric="units",
            dimensions=[],
            baseline_window=baseline,
            anomaly_window=anomaly,
        )
