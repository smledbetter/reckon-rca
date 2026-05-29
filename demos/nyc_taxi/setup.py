"""Download NYC Yellow Taxi parquet + zone lookup, register a DuckDB view.

Files come from the official NYC TLC trip-record CDN (no authentication).
Cached under ``data/raw/nyc_taxi/`` (gitignored). Running this script twice
is a no-op for files already present.

Usage:
    python -m demos.nyc_taxi.setup --months 2020-02 2020-03
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

import duckdb
import httpx

from demos.nyc_taxi.spec import NYC_TAXI_SPEC
from reckon_rca.adapters.warehouse import WarehouseAdapter

CDN_BASE = "https://d37ci6vzurychx.cloudfront.net"
PARQUET_URL_TEMPLATE = CDN_BASE + "/trip-data/yellow_tripdata_{month}.parquet"
ZONE_LOOKUP_URL = CDN_BASE + "/misc/taxi_zone_lookup.csv"

DEFAULT_DATA_DIR = (
    Path(__file__).resolve().parent.parent.parent / "data" / "raw" / "nyc_taxi"
)


@dataclass
class NycTaxiContext:
    """A bound NYC Taxi data context: DuckDB connection + adapter ready to use."""

    connection: duckdb.DuckDBPyConnection
    adapter: WarehouseAdapter
    months_loaded: tuple[str, ...]
    data_dir: Path


def setup_nyc_taxi(
    months: list[str],
    data_dir: Path | None = None,
    connection: duckdb.DuckDBPyConnection | None = None,
) -> NycTaxiContext:
    """Download (if needed) and register NYC Yellow Taxi data.

    Parameters
    ----------
    months
        List of ``YYYY-MM`` strings, e.g. ``["2020-02", "2020-03"]``.
    data_dir
        Where to cache parquet + lookup CSV. Defaults to ``data/raw/nyc_taxi/``
        under the package root.
    connection
        Existing DuckDB connection to register into. New in-memory connection
        if ``None``.
    """
    data_dir = data_dir or DEFAULT_DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)

    parquet_paths: list[Path] = []
    for month in months:
        parquet_path = data_dir / f"yellow_tripdata_{month}.parquet"
        if not parquet_path.exists():
            url = PARQUET_URL_TEMPLATE.format(month=month)
            _download(url, parquet_path)
        parquet_paths.append(parquet_path)

    lookup_path = data_dir / "taxi_zone_lookup.csv"
    if not lookup_path.exists():
        _download(ZONE_LOOKUP_URL, lookup_path)

    if connection is None:
        connection = duckdb.connect(":memory:")

    # Build a single view across all loaded months × the zone lookup join.
    # DuckDB reads parquet directly via ``read_parquet`` glob.
    parquet_paths_sql = ", ".join(f"'{p.as_posix()}'" for p in parquet_paths)
    connection.execute(f"""
        CREATE OR REPLACE VIEW nyc_taxi_raw AS
        SELECT * FROM read_parquet([{parquet_paths_sql}], union_by_name=true)
    """)
    connection.execute(f"""
        CREATE OR REPLACE VIEW nyc_taxi_zone_lookup AS
        SELECT * FROM read_csv('{lookup_path.as_posix()}', header=true)
    """)
    # NYC TLC Yellow Taxi parquet has used ``tpep_pickup_datetime`` since
    # 2015. Pre-2015 data uses an older schema (``Trip_Pickup_DateTime``)
    # that v0.1 does not target — extend this view if you load those years.
    connection.execute("""
        CREATE OR REPLACE VIEW nyc_taxi_trips AS
        SELECT
            t.tpep_pickup_datetime AS pickup_datetime,
            t.PULocationID AS pickup_location_id,
            COALESCE(z.Borough, 'Unknown') AS pickup_borough,
            COALESCE(z.Zone, 'Unknown') AS pickup_zone,
            COALESCE(z.service_zone, 'Unknown') AS pickup_service_zone,
            t.VendorID AS vendor_id,
            t.payment_type AS payment_type,
            t.passenger_count AS passenger_count,
            t.fare_amount AS fare_amount,
            t.total_amount AS total_amount
        FROM nyc_taxi_raw t
        LEFT JOIN nyc_taxi_zone_lookup z ON t.PULocationID = z.LocationID
    """)

    adapter = WarehouseAdapter(
        spec=NYC_TAXI_SPEC,
        connection=connection,
        discovery_source="compiled_from_telemetry",
        discovery_notes=f"NYC TLC parquet: {', '.join(months)}",
    )
    return NycTaxiContext(
        connection=connection,
        adapter=adapter,
        months_loaded=tuple(months),
        data_dir=data_dir,
    )


def _download(url: str, dest: Path) -> None:
    """Stream-download with a progress line. Raises on non-2xx."""
    print(f"[setup] Downloading {url}", file=sys.stderr)
    with httpx.stream("GET", url, follow_redirects=True, timeout=300.0) as response:
        response.raise_for_status()
        total = int(response.headers.get("content-length", 0))
        downloaded = 0
        tmp_path = dest.with_suffix(dest.suffix + ".tmp")
        with open(tmp_path, "wb") as fh:
            for chunk in response.iter_bytes(chunk_size=1 << 20):  # 1 MiB
                fh.write(chunk)
                downloaded += len(chunk)
                if total:
                    pct = (downloaded / total) * 100
                    print(
                        f"\r[setup] {dest.name}: {downloaded / 1e6:.1f} / "
                        f"{total / 1e6:.1f} MB ({pct:.0f}%)",
                        end="",
                        file=sys.stderr,
                    )
        print(file=sys.stderr)
        tmp_path.replace(dest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download NYC Yellow Taxi data")
    parser.add_argument(
        "--months",
        nargs="+",
        required=True,
        help="Months to download in YYYY-MM format, e.g. 2020-02 2020-03",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="Where to cache downloaded files",
    )
    args = parser.parse_args(argv)
    context = setup_nyc_taxi(months=args.months, data_dir=args.data_dir)
    row_count = context.connection.execute(
        "SELECT COUNT(*) FROM nyc_taxi_trips"
    ).fetchone()[0]
    print(
        f"[setup] Registered {row_count:,} trips across {len(args.months)} months "
        f"into view `nyc_taxi_trips`",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
