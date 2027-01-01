#!/usr/bin/env python3
"""Measure the forecast against the baselines it has to beat.

The data is a time series, so the split is by time and never random: training
on Tuesday to predict Monday would leak the answer. The history is cut into

    train      -> builds the weekly profile
    validation -> picks the one free parameter (how much of the profile to apply)
    test       -> reported below, and never looked at while choosing anything

and three predictors are compared at several horizons:

    persistence  the station has as many bikes as it has right now
    profile      the station has as many bikes as it usually has at that
                 time of day
    drift        the station has as many bikes as it has right now, plus the
                 change the profile expects between now and then

Mean absolute error is in bikes. Lower is better, and persistence is the bar:
a model that cannot beat "nothing will change" is not a model.

Run with:
    set -a; . ./.env; set +a
    python3 evaluate.py
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import timedelta

import psycopg2

import forecast

HORIZONS_MINUTES = (15, 30, 60, 120, 240)

# How much of the profile's expected change to actually apply. 0 is plain
# persistence and 1 is the full profile shape; anything in between shrinks the
# correction, which is the usual defence against a noisy profile.
SHRINK_CANDIDATES = (0.0, 0.25, 0.5, 0.75, 1.0)

# Origins are sampled one per station per half hour instead of every poll.
# Consecutive polls five minutes apart are almost the same prediction problem,
# so counting all of them would inflate the sample size without adding
# information, and would make the evaluation slower than the training.
ORIGIN_EVERY_MINUTES = 30

_LOCAL_TARGET = forecast.local_expr("p.target_at")
_LOCAL_ORIGIN = forecast.local_expr("p.origin_at")

PAIRS_SQL = f"""
WITH origins AS (
    SELECT DISTINCT ON (station_id, bucket)
           station_id, observed_at, bikes_available
    FROM (
        SELECT station_id, observed_at, bikes_available,
               date_trunc('hour', observed_at)
                 + make_interval(mins => {ORIGIN_EVERY_MINUTES}
                     * floor(extract(minute FROM observed_at) / {ORIGIN_EVERY_MINUTES})::int) AS bucket
        FROM station_readings
        WHERE observed_at >= %(start)s AND observed_at < %(end)s
    ) s
    ORDER BY station_id, bucket, observed_at
),
pairs AS (
    SELECT o.station_id,
           o.observed_at     AS origin_at,
           o.bikes_available AS current_bikes,
           t.observed_at     AS target_at,
           t.bikes_available AS actual
    FROM origins o
    JOIN LATERAL (
        SELECT observed_at, bikes_available
        FROM station_readings r
        WHERE r.station_id = o.station_id
          AND r.observed_at >= o.observed_at + make_interval(mins => %(horizon)s)
          AND r.observed_at <  o.observed_at + make_interval(mins => %(horizon)s + 10)
        ORDER BY r.observed_at
        LIMIT 1
    ) t ON TRUE
)
SELECT p.current_bikes,
       p.actual,
       target.bikes_median AS target_median,
       origin.bikes_median AS origin_median,
       coalesce(st.capacity, 1000) AS capacity
FROM pairs p
JOIN stations st ON st.station_id = p.station_id
LEFT JOIN eval_profile target
       ON target.station_id = p.station_id
      AND target.day_type = {forecast.day_type_expr(_LOCAL_TARGET)}
      AND target.slot = {forecast.slot_expr(_LOCAL_TARGET)}
LEFT JOIN eval_profile origin
       ON origin.station_id = p.station_id
      AND origin.day_type = {forecast.day_type_expr(_LOCAL_ORIGIN)}
      AND origin.slot = {forecast.slot_expr(_LOCAL_ORIGIN)}
"""


def connect():
    return psycopg2.connect(
        host=os.environ.get("PGHOST", "127.0.0.1"),
        port=os.environ.get("PGPORT", "5432"),
        dbname=os.environ["PGDATABASE"],
        user=os.environ["PGUSER"],
        password=os.environ["PGPASSWORD"],
    )


def build_eval_profile(cursor, since, until) -> int:
    """Rebuild the temporary profile table from one window of history only."""
    cursor.execute("DROP TABLE IF EXISTS eval_profile")
    cursor.execute(
        f"""
        CREATE TEMP TABLE eval_profile AS
        SELECT * FROM ({forecast.PROFILE_SQL}) AS p WHERE samples >= 5
        """,
        {"since": since, "until": until},
    )
    rows = cursor.rowcount
    cursor.execute(
        "CREATE UNIQUE INDEX ON eval_profile (station_id, day_type, slot)"
    )
    cursor.execute("ANALYZE eval_profile")
    return rows


def score(cursor, start, end, horizon: int, shrinks) -> dict:
    """Mean absolute error of every predictor at one horizon."""
    cursor.execute(PAIRS_SQL, {"start": start, "end": end, "horizon": horizon})
    rows = cursor.fetchall()

    totals = {"persistence": 0.0, "profile": 0.0}
    totals.update({f"drift_{k}": 0.0 for k in shrinks})
    covered = 0

    for current_bikes, actual, target_median, origin_median, capacity in rows:
        current = float(current_bikes)
        actual = float(actual)
        totals["persistence"] += abs(current - actual)

        level = current if target_median is None else float(target_median)
        totals["profile"] += abs(forecast.clamp(level, capacity) - actual)

        if target_median is None or origin_median is None:
            expected_change = 0.0
        else:
            expected_change = float(target_median) - float(origin_median)
            covered += 1
        for k in shrinks:
            prediction = forecast.clamp(current + k * expected_change, capacity)
            totals[f"drift_{k}"] += abs(prediction - actual)

    n = len(rows)
    result = {"pairs": n, "profile_coverage": covered / n if n else 0.0}
    result.update({name: total / n for name, total in totals.items()} if n else {})
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test-days", type=int, default=3)
    parser.add_argument("--validation-days", type=int, default=2)
    args = parser.parse_args()

    connection = connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT min(observed_at), max(observed_at) FROM station_readings"
            )
            first, last = cursor.fetchone()
            if first is None:
                print("no readings yet", file=sys.stderr)
                return 1

            test_start = last - timedelta(days=args.test_days)
            validation_start = test_start - timedelta(days=args.validation_days)
            print(
                f"history {first:%Y-%m-%d %H:%M} .. {last:%Y-%m-%d %H:%M}\n"
                f"train      {first:%Y-%m-%d %H:%M} .. {validation_start:%Y-%m-%d %H:%M}\n"
                f"validation {validation_start:%Y-%m-%d %H:%M} .. {test_start:%Y-%m-%d %H:%M}\n"
                f"test       {test_start:%Y-%m-%d %H:%M} .. {last:%Y-%m-%d %H:%M}\n"
            )

            # --- validation: pick the shrink factor, having seen the training window only.
            cells = build_eval_profile(cursor, first, validation_start)
            print(f"profile cells from the training window: {cells}")
            totals = {k: 0.0 for k in SHRINK_CANDIDATES}
            for horizon in HORIZONS_MINUTES:
                row = score(cursor, validation_start, test_start, horizon, SHRINK_CANDIDATES)
                for k in SHRINK_CANDIDATES:
                    totals[k] += row[f"drift_{k}"]
            best_k = min(totals, key=totals.get)
            print("validation MAE summed over horizons, by shrink factor:")
            for k in SHRINK_CANDIDATES:
                mark = "  <- chosen" if k == best_k else ""
                print(f"  k={k:<5} {totals[k]:.3f}{mark}")

            # --- test: the profile may now use the validation window too,
            # because the shrink factor is already fixed and the test window stays untouched.
            cells = build_eval_profile(cursor, first, test_start)
            print(f"\nprofile cells from train+validation: {cells}")
            print(
                f"\ntest MAE in bikes (shrink k={best_k})\n"
                f"{'horizon':>8} {'pairs':>8} {'cover':>6} "
                f"{'persistence':>12} {'profile':>9} {'drift':>9} {'gain':>7}"
            )
            for horizon in HORIZONS_MINUTES:
                row = score(cursor, test_start, last, horizon, (best_k,))
                blend = row[f"drift_{best_k}"]
                gain = 100.0 * (row["persistence"] - blend) / row["persistence"]
                print(
                    f"{horizon:>6} m {row['pairs']:>8} "
                    f"{row['profile_coverage']:>5.0%} "
                    f"{row['persistence']:>12.3f} {row['profile']:>9.3f} "
                    f"{blend:>9.3f} {gain:>6.1f}%"
                )
        connection.rollback()
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
