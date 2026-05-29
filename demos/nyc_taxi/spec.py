"""WarehouseSpec for NYC Yellow Taxi.

The fact table is a DuckDB view (``nyc_taxi_trips``) that joins the raw
parquet files with the zone lookup so we can dimension by ``pickup_borough``
/ ``pickup_zone`` / ``pickup_service_zone`` directly. Setup creates the view;
this module just declares the spec.
"""

from __future__ import annotations

from reckon_rca.adapters.warehouse import DimensionDef, MetricDef, WarehouseSpec

NYC_TAXI_SPEC = WarehouseSpec(
    fact_table="nyc_taxi_trips",
    time_column="pickup_datetime",
    dimensions=(
        DimensionDef(name="borough", column="pickup_borough"),
        DimensionDef(name="zone", column="pickup_zone", hierarchy=("pickup_borough",)),
        DimensionDef(name="service_zone", column="pickup_service_zone"),
        DimensionDef(name="vendor", column="vendor_id"),
        DimensionDef(name="payment_type", column="payment_type"),
    ),
    metrics=(
        MetricDef(name="trip_count", aggregation_sql="COUNT(*)"),
        MetricDef(name="total_fare", aggregation_sql="SUM(fare_amount)"),
        MetricDef(name="avg_fare", aggregation_sql="AVG(fare_amount)"),
    ),
    spec_version="nyc-yellow-taxi-v0",
)
