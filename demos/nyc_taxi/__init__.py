"""NYC Yellow Taxi demo. Downloads TLC parquet + zone lookup, registers
DuckDB view, exposes a ``WarehouseSpec`` for the joined view, and runs
canonical Gate 1 / Gate 6 scenarios.
"""

from demos.nyc_taxi.setup import (
    DEFAULT_DATA_DIR,
    NycTaxiContext,
    setup_nyc_taxi,
)
from demos.nyc_taxi.spec import NYC_TAXI_SPEC

__all__ = [
    "DEFAULT_DATA_DIR",
    "NYC_TAXI_SPEC",
    "NycTaxiContext",
    "setup_nyc_taxi",
]
