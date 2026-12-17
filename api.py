#!/usr/bin/env python3
"""Read-only HTTP API over the collected Valenbisi data.

Exposes the current state of the network and the recent history of a single
station. It only reads: nothing here writes to the database, and the collector
(collect.py) remains the only writer.

Run with:
    set -a; . ./.env; set +a
    uvicorn api:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime
from typing import Optional

import psycopg2
import psycopg2.extras
from fastapi import FastAPI, HTTPException, Query
from psycopg2 import pool
from pydantic import BaseModel

app = FastAPI(
    title="Valenbisi AI — read API",
    description="Current state and recent history of the Valenbisi network.",
    version="0.1.0",
)

# A small connection pool, created once at import time. The host is a
# Raspberry Pi: opening a connection per request would be wasteful, and an
# unbounded pool could starve the PostgreSQL instance that the other project
# on this machine also uses.
_pool = pool.ThreadedConnectionPool(
    minconn=1,
    maxconn=4,
    host=os.environ.get("PGHOST", "127.0.0.1"),
    port=os.environ.get("PGPORT", "5432"),
    dbname=os.environ["PGDATABASE"],
    user=os.environ["PGUSER"],
    password=os.environ["PGPASSWORD"],
)


@contextmanager
def get_cursor():
    connection = _pool.getconn()
    try:
        with connection.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cursor:
            yield cursor
        connection.rollback()  # read-only: never leave a transaction open
    finally:
        _pool.putconn(connection)


class Station(BaseModel):
    station_id: str
    name: str
    address: Optional[str] = None
    lat: float
    lon: float
    capacity: Optional[int] = None


class StationState(Station):
    observed_at: Optional[datetime] = None
    bikes_available: Optional[int] = None
    docks_available: Optional[int] = None
    is_renting: Optional[bool] = None
    is_returning: Optional[bool] = None


class Reading(BaseModel):
    observed_at: datetime
    bikes_available: int
    docks_available: int
    is_renting: Optional[bool] = None
    is_returning: Optional[bool] = None


@app.get("/health", summary="Service and data freshness")
def health() -> dict:
    with get_cursor() as cursor:
        cursor.execute(
            """
            SELECT count(*) AS readings,
                   max(observed_at) AS latest_observation
            FROM station_readings
            """
        )
        row = cursor.fetchone()
    latest = row["latest_observation"]
    age_seconds = None
    if latest is not None:
        age_seconds = int((datetime.now(tz=latest.tzinfo) - latest).total_seconds())
    return {
        "status": "ok",
        "readings": row["readings"],
        "latest_observation": latest,
        "seconds_since_latest_observation": age_seconds,
    }


@app.get("/stations", response_model=list[StationState], summary="Current state of every station")
def list_stations() -> list[dict]:
    # DISTINCT ON picks the newest reading per station in one pass; it pairs
    # with the (station_id, observed_at DESC) index.
    with get_cursor() as cursor:
        cursor.execute(
            """
            SELECT s.station_id, s.name, s.address, s.lat, s.lon, s.capacity,
                   r.observed_at, r.bikes_available, r.docks_available,
                   r.is_renting, r.is_returning
            FROM stations s
            LEFT JOIN LATERAL (
                SELECT observed_at, bikes_available, docks_available,
                       is_renting, is_returning
                FROM station_readings
                WHERE station_id = s.station_id
                ORDER BY observed_at DESC
                LIMIT 1
            ) r ON TRUE
            ORDER BY s.name
            """
        )
        return cursor.fetchall()


@app.get("/stations/{station_id}", response_model=StationState, summary="Current state of one station")
def get_station(station_id: str) -> dict:
    with get_cursor() as cursor:
        cursor.execute(
            """
            SELECT s.station_id, s.name, s.address, s.lat, s.lon, s.capacity,
                   r.observed_at, r.bikes_available, r.docks_available,
                   r.is_renting, r.is_returning
            FROM stations s
            LEFT JOIN LATERAL (
                SELECT observed_at, bikes_available, docks_available,
                       is_renting, is_returning
                FROM station_readings
                WHERE station_id = s.station_id
                ORDER BY observed_at DESC
                LIMIT 1
            ) r ON TRUE
            WHERE s.station_id = %s
            """,
            (station_id,),
        )
        row = cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown station {station_id}")
    return row


@app.get(
    "/stations/{station_id}/history",
    response_model=list[Reading],
    summary="Recent history of one station",
)
def get_station_history(
    station_id: str,
    hours: int = Query(24, ge=1, le=168, description="How far back to look, in hours"),
    limit: int = Query(500, ge=1, le=5000, description="Maximum number of readings"),
) -> list[dict]:
    with get_cursor() as cursor:
        cursor.execute("SELECT 1 FROM stations WHERE station_id = %s", (station_id,))
        if cursor.fetchone() is None:
            raise HTTPException(status_code=404, detail=f"unknown station {station_id}")

        cursor.execute(
            """
            SELECT observed_at, bikes_available, docks_available,
                   is_renting, is_returning
            FROM station_readings
            WHERE station_id = %s
              AND observed_at >= now() - make_interval(hours => %s)
            ORDER BY observed_at DESC
            LIMIT %s
            """,
            (station_id, hours, limit),
        )
        return cursor.fetchall()
