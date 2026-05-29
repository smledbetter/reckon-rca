"""Test fixtures: in-memory DuckDB with NYC-Taxi-shaped and M5-Walmart-shaped
sample data.

The fixtures are synthetic but schema-faithful — they exercise the same code
path real data would. Real-data smoke tests (NYC TLC parquet + M5 Kaggle CSV)
ship as a separate ``demos/data/`` script in a follow-on milestone, since
fetching them requires HTTPS / Kaggle credentials and lives outside the
unit-test surface.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta

import duckdb
import pytest

from reckon_rca.adapters.warehouse import (
    DimensionDef,
    MetricDef,
    WarehouseAdapter,
    WarehouseSpec,
    register_table_from_records,
)


@pytest.fixture
def duckdb_conn() -> Iterator[duckdb.DuckDBPyConnection]:
    conn = duckdb.connect(":memory:")
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# NYC Yellow Taxi-shaped fixture
#
# Schema follows NYC TLC parquet: pickup datetime, borough, vendor,
# payment_type, passenger_count, fare_amount. We synthesize a few days of
# trips across two boroughs so compute_metric returns multiple groups.
# ---------------------------------------------------------------------------


NYC_TAXI_SPEC = WarehouseSpec(
    fact_table="nyc_taxi_trips",
    time_column="pickup_datetime",
    dimensions=(
        DimensionDef(name="borough", column="pickup_borough"),
        DimensionDef(name="vendor", column="vendor_id"),
        DimensionDef(name="payment_type", column="payment_type"),
    ),
    metrics=(
        MetricDef(name="trip_count", aggregation_sql="COUNT(*)"),
        MetricDef(name="total_fare", aggregation_sql="SUM(fare_amount)"),
    ),
    spec_version="nyc-taxi-v0",
)


@pytest.fixture
def nyc_taxi_adapter(duckdb_conn: duckdb.DuckDBPyConnection) -> WarehouseAdapter:
    base = datetime(2020, 3, 1)
    rows = []
    boroughs = ["Manhattan", "Brooklyn"]
    vendors = ["VTS", "CMT"]
    payment_types = ["card", "cash"]
    for day_offset in range(5):
        for borough in boroughs:
            for vendor in vendors:
                for payment_type in payment_types:
                    # Vary trip count by borough so anomaly tests have signal.
                    trips_today = 10 if borough == "Manhattan" else 4
                    for trip_n in range(trips_today):
                        rows.append(
                            {
                                "pickup_datetime": base + timedelta(days=day_offset, hours=trip_n),
                                "pickup_borough": borough,
                                "vendor_id": vendor,
                                "payment_type": payment_type,
                                "passenger_count": 1 + (trip_n % 3),
                                "fare_amount": 12.5 + trip_n * 0.5,
                            }
                        )
    register_table_from_records(duckdb_conn, "nyc_taxi_trips", rows)
    return WarehouseAdapter(spec=NYC_TAXI_SPEC, connection=duckdb_conn)


# ---------------------------------------------------------------------------
# M5 Walmart-shaped fixture
#
# Schema follows the long-format unrolling of M5: one row per (item, store,
# date), with hierarchy item < dept < cat and store < state. Real M5 ships
# wide-format with 1,941 day columns; we use the long format because that's
# what compute_metric works against and what most analytical SQL expects.
# ---------------------------------------------------------------------------


M5_WALMART_SPEC = WarehouseSpec(
    fact_table="m5_sales",
    time_column="d_date",
    dimensions=(
        DimensionDef(name="state", column="state_id"),
        DimensionDef(name="store", column="store_id", hierarchy=("state_id",)),
        DimensionDef(name="cat", column="cat_id"),
        DimensionDef(name="dept", column="dept_id", hierarchy=("cat_id",)),
        DimensionDef(name="item", column="item_id", hierarchy=("dept_id", "cat_id")),
    ),
    metrics=(MetricDef(name="unit_sales", aggregation_sql="SUM(units)"),),
    spec_version="m5-walmart-v0",
)


@pytest.fixture
def m5_walmart_adapter(duckdb_conn: duckdb.DuckDBPyConnection) -> WarehouseAdapter:
    base = datetime(2016, 1, 29)  # M5's d_1 date in real data
    rows = []
    state_to_stores = {
        "CA": ["CA_1", "CA_2"],
        "TX": ["TX_1"],
        "WI": ["WI_1"],
    }
    cat_to_depts = {
        "FOODS": ["FOODS_1", "FOODS_3"],
        "HOBBIES": ["HOBBIES_1"],
    }
    for day_offset in range(7):
        date = base + timedelta(days=day_offset)
        for state, stores in state_to_stores.items():
            for store in stores:
                for cat, depts in cat_to_depts.items():
                    for dept in depts:
                        for item_n in range(2):
                            item_id = f"{dept}_{item_n:03d}"
                            # SNAP_TX bumps FOODS_3 sales in Texas on day 0.
                            is_snap_tx_day = (
                                state == "TX" and dept == "FOODS_3" and day_offset == 0
                            )
                            snap_bump = 3 if is_snap_tx_day else 0
                            rows.append(
                                {
                                    "d_date": date,
                                    "state_id": state,
                                    "store_id": store,
                                    "cat_id": cat,
                                    "dept_id": dept,
                                    "item_id": item_id,
                                    "units": 5 + snap_bump,
                                }
                            )
    register_table_from_records(duckdb_conn, "m5_sales", rows)
    return WarehouseAdapter(spec=M5_WALMART_SPEC, connection=duckdb_conn)
