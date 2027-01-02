#!/usr/bin/env python3
"""Shared pieces of the bike-availability forecast.

What is served is the predictor that won on held-out days, and on this data
that predictor is persistence: the station will have about as many bikes in an
hour as it has now. The per-station weekly profile (the median number of bikes
for that station, day type and half-hour of the local day) is built and
returned anyway, as context for a human reading the answer, but it is not the
prediction, because evaluate.py shows it loses at every horizon measured. See
README.md for the table and docs/decisions.md, decision 12, for the reasoning.

Everything that both training and serving need lives here, so the profile can
never be computed one way by train.py and another way by api.py.
"""

from __future__ import annotations

# The slot is a half-hour of the *local* day. What is being modelled is human
# behaviour -- commuting, lunch, nightlife -- which follows the wall clock, so
# it has to survive the daylight-saving change. UTC would smear the morning
# peak across two slots for half the year.
LOCAL_TZ = "Europe/Madrid"
SLOT_MINUTES = 30
SLOTS_PER_DAY = 24 * 60 // SLOT_MINUTES

# Mean absolute error of the served predictor, in bikes, as measured by
# evaluate.py: profile trained on 17-29 December 2026, parameter chosen on
# 28-29 December, reported on the untouched 30 December 2026 - 1 January 2027
# window (about 40,000 station-pairs per horizon). These are reported by the
# API so that a caller can see how much to trust a number, and they are facts
# about one measurement, not a guarantee: re-run evaluate.py and update them.
MEASURED_MAE_BIKES = {15: 0.50, 30: 0.80, 60: 1.23, 120: 1.80, 240: 2.61}
MEASURED_ON = "2027-01-02"

# The slot and day-type arithmetic, as SQL, written once. Training,
# evaluation and serving all call these, so a profile can never be bucketed
# one way when it is built and another way when it is read.
def local_expr(column: str) -> str:
    return f"({column} AT TIME ZONE '{LOCAL_TZ}')"


def day_type_expr(local: str) -> str:
    return f"(CASE WHEN extract(isodow FROM {local}) >= 6 THEN 1 ELSE 0 END)::smallint"


def slot_expr(local: str) -> str:
    per_hour = 60 // SLOT_MINUTES
    return (
        f"(extract(hour FROM {local}) * {per_hour}"
        f" + floor(extract(minute FROM {local}) / {SLOT_MINUTES}))::smallint"
    )


# The one definition of a profile, shared by training and evaluation. The
# caller supplies the time window, so the evaluation can train on the past
# only. day_type is 0 for Monday-Friday and 1 for the weekend. Readings taken
# while the station was closed are left out: they describe the station being
# out of service, not the demand the model is meant to learn.
PROFILE_SQL = f"""
SELECT station_id,
       {day_type_expr('lt')} AS day_type,
       {slot_expr('lt')} AS slot,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY bikes_available) AS bikes_median,
       avg(bikes_available) AS bikes_mean,
       count(*) AS samples
FROM (
    SELECT station_id,
           bikes_available,
           {local_expr('observed_at')} AS lt
    FROM station_readings
    WHERE observed_at >= %(since)s
      AND observed_at < %(until)s
      AND is_renting IS NOT FALSE
) AS local_readings
GROUP BY 1, 2, 3
"""


def expected_error(horizon_minutes: float) -> float:
    """Measured MAE at this horizon, interpolated between the measured ones."""
    points = sorted(MEASURED_MAE_BIKES.items())
    if horizon_minutes <= points[0][0]:
        return points[0][1]
    if horizon_minutes >= points[-1][0]:
        return points[-1][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= horizon_minutes <= x1:
            ratio = (horizon_minutes - x0) / (x1 - x0)
            return round(y0 + ratio * (y1 - y0), 2)
    return points[-1][1]


def clamp(value: float | None, capacity: int | None) -> float | None:
    """A station cannot hold fewer than zero bikes, nor more than its docks."""
    if value is None:
        return None
    value = max(0.0, value)
    if capacity:
        value = min(float(capacity), value)
    return value


def predict(current: float | None, typical: float | None, capacity: int | None) -> float | None:
    """The served prediction: the current reading, bounded by the docks.

    The horizon does not appear here, which is the honest shape of the model:
    persistence says nothing about time passing. The profile is only the
    fallback for a station that has no reading at all.
    """
    value = current if current is not None else typical
    return clamp(value, capacity)
