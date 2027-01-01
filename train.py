#!/usr/bin/env python3
"""Rebuild the weekly-profile model in station_profiles.

The whole computation happens inside PostgreSQL: the aggregation reads about a
million rows, and pulling those into Python on a 32-bit Raspberry Pi userland
would cost more memory than the machine has to spare. The result is a few
thousand rows.

Run with:
    set -a; . ./.env; set +a
    python3 train.py
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

import psycopg2

import forecast

# Cells below this many samples are dropped rather than served: a "profile"
# built from one or two readings is the reading itself with extra steps, and
# the blend already covers the short horizons where that would matter.
MIN_SAMPLES = 5


def connect():
    return psycopg2.connect(
        host=os.environ.get("PGHOST", "127.0.0.1"),
        port=os.environ.get("PGPORT", "5432"),
        dbname=os.environ["PGDATABASE"],
        user=os.environ["PGUSER"],
        password=os.environ["PGPASSWORD"],
    )


def train(connection, days: int) -> dict:
    until = datetime.now(tz=timezone.utc)
    since = until - timedelta(days=days)
    with connection.cursor() as cursor:
        # Replacing the model is one transaction: the API must never read a
        # half-rebuilt profile table.
        cursor.execute("TRUNCATE station_profiles")
        cursor.execute(
            f"""
            INSERT INTO station_profiles
                (station_id, day_type, slot, bikes_median, bikes_mean, samples)
            SELECT station_id, day_type, slot, bikes_median, bikes_mean, samples
            FROM ({forecast.PROFILE_SQL}) AS p
            WHERE samples >= %(min_samples)s
            """,
            {"since": since, "until": until, "min_samples": MIN_SAMPLES},
        )
        inserted = cursor.rowcount
        cursor.execute(
            """
            SELECT count(DISTINCT station_id) AS stations,
                   min(samples) AS min_samples,
                   round(avg(samples)::numeric, 1) AS avg_samples
            FROM station_profiles
            """
        )
        stations, min_samples, avg_samples = cursor.fetchone()
    connection.commit()
    return {
        "rows": inserted,
        "stations": stations,
        "min_samples": min_samples,
        "avg_samples": avg_samples,
        "window_days": days,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--days",
        type=int,
        default=28,
        help="How much history to train on. Older behaviour is not better "
        "behaviour: a month keeps the profile current as the city changes.",
    )
    args = parser.parse_args()

    connection = connect()
    try:
        stats = train(connection, args.days)
    finally:
        connection.close()

    expected = forecast.SLOTS_PER_DAY * 2
    print(
        "trained profiles rows={rows} stations={stations} "
        "window_days={window_days} samples_per_cell min={min_samples} "
        "avg={avg_samples} (a full station has {expected} cells)".format(
            expected=expected, **stats
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
