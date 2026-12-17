#!/bin/sh
# Build and test the dbt models over the Parquet lake with open-source dbt v2 (dbt-oss, Apache-2.0).
# Install:  brew tap dbt-labs/dbt && brew install dbt-labs/dbt/dbt-core
# (not the tap's `dbt` formula, which is the non-open-source Fusion build). DBT_BIN=/path/to/dbt overrides.
set -eu

cd "$(dirname "$0")/dbt"
LAKE="${VYANA_LAKE_DIR:-../lake}"
if ! find "$LAKE/vitals" -name '*.parquet' 2>/dev/null | grep -q .; then
    echo "The Parquet lake ($LAKE) has no data yet, so there is nothing for dbt to build."
    echo "Create history first:  uv run vyana-sim --device-dir .sim_devices_history backfill --days 3"
    echo "Then export it:        uv run vyana-archive"
    echo "(Only finished hours are exported, so a stack started minutes ago has nothing to archive yet.)"
    exit 1
fi

DBT="${DBT_BIN:-$(command -v dbt || true)}"
if [ -z "$DBT" ] || ! "$DBT" --version 2>/dev/null | grep -q "dbt-oss"; then
    echo "Open-source dbt v2 (dbt-oss) is not installed."
    echo "Install it with:  brew tap dbt-labs/dbt && brew install dbt-labs/dbt/dbt-core"
    exit 1
fi

echo "Using $("$DBT" --version 2>/dev/null | head -1) → dbt/vyana.duckdb"
exec "$DBT" build --profiles-dir . "$@"
