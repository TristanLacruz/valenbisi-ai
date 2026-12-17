#!/usr/bin/env python3
"""Collect one snapshot of the Valenbisi network into PostgreSQL.

Data source: the GBFS v3.0 feed published by JCDecaux for the "valence"
contract (https://api.cyclocity.fr/contracts/valence/gbfs/v3). The feed is
open and needs no API key.

The script performs a single fetch-and-store cycle and exits; scheduling is
left to systemd. Configuration comes from the environment (see .env.example).
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras
import requests

LOG = logging.getLogger("valenbisi")

DEFAULT_BASE_URL = "https://api.cyclocity.fr/contracts/valence/gbfs/v3"
HTTP_TIMEOUT = 30
USER_AGENT = "valenbisi-ai-collector/0.1 (+personal portfolio project)"


def pick_name(value) -> str:
    """GBFS v3 names are a list of {text, language} objects; v2 used a string."""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value:
        for entry in value:
            if entry.get("language") == "es":
                return entry.get("text", "")
        return value[0].get("text", "")
    return ""


def parse_timestamp(value) -> datetime | None:
    """GBFS v3 timestamps are RFC 3339 strings; v2 used POSIX seconds."""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def fetch(session: requests.Session, base_url: str, feed: str) -> dict:
    url = f"{base_url.rstrip('/')}/{feed}.json"
    response = session.get(url, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    if "data" not in payload:
        raise ValueError(f"{url} returned no 'data' key")
    return payload


def upsert_stations(cursor, stations: list[dict]) -> int:
    rows = [
        (
            station["station_id"],
            pick_name(station.get("name")),
            station.get("address"),
            station["lat"],
            station["lon"],
            station.get("capacity"),
        )
        for station in stations
        if station.get("lat") is not None and station.get("lon") is not None
    ]
    psycopg2.extras.execute_values(
        cursor,
        """
        INSERT INTO stations (station_id, name, address, lat, lon, capacity)
        VALUES %s
        ON CONFLICT (station_id) DO UPDATE SET
            name = EXCLUDED.name,
            address = EXCLUDED.address,
            lat = EXCLUDED.lat,
            lon = EXCLUDED.lon,
            capacity = EXCLUDED.capacity,
            updated_at = now()
        """,
        rows,
        page_size=200,
    )
    return len(rows)


def insert_readings(cursor, statuses: list[dict], observed_at: datetime) -> int:
    # Readings for stations missing from station_information would violate the
    # foreign key, so they are dropped instead of failing the whole batch.
    cursor.execute("SELECT station_id FROM stations")
    known = {row[0] for row in cursor.fetchall()}

    rows = []
    for status in statuses:
        station_id = status["station_id"]
        bikes = status.get("num_vehicles_available", status.get("num_bikes_available"))
        docks = status.get("num_docks_available")
        if station_id not in known or bikes is None or docks is None:
            continue
        rows.append(
            (
                station_id,
                observed_at,
                parse_timestamp(status.get("last_reported")),
                bikes,
                docks,
                status.get("num_vehicles_disabled", status.get("num_bikes_disabled")),
                status.get("num_docks_disabled"),
                status.get("is_installed"),
                status.get("is_renting"),
                status.get("is_returning"),
            )
        )

    dropped = len(statuses) - len(rows)
    if dropped:
        LOG.warning("skipped %d status entries (unknown station or missing counts)", dropped)

    # execute_values reports rowcount for its last page only, so count the rows
    # the statement actually returns instead.
    inserted = psycopg2.extras.execute_values(
        cursor,
        """
        INSERT INTO station_readings (
            station_id, observed_at, station_last_reported,
            bikes_available, docks_available, bikes_disabled, docks_disabled,
            is_installed, is_renting, is_returning
        )
        VALUES %s
        ON CONFLICT (station_id, observed_at) DO NOTHING
        RETURNING 1
        """,
        rows,
        page_size=200,
        fetch=True,
    )
    return len(inserted)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    base_url = os.environ.get("GBFS_BASE_URL", DEFAULT_BASE_URL)
    dsn_params = {
        "host": os.environ.get("PGHOST", "127.0.0.1"),
        "port": os.environ.get("PGPORT", "5432"),
        "dbname": os.environ["PGDATABASE"],
        "user": os.environ["PGUSER"],
        "password": os.environ["PGPASSWORD"],
    }

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    try:
        information = fetch(session, base_url, "station_information")
        status = fetch(session, base_url, "station_status")
    except (requests.RequestException, ValueError) as exc:
        LOG.error("feed unavailable: %s", exc)
        return 1
    finally:
        session.close()

    # The feed's own publication time identifies the snapshot; fall back to the
    # local clock if it is missing or malformed.
    observed_at = parse_timestamp(status.get("last_updated")) or datetime.now(tz=timezone.utc)

    try:
        with psycopg2.connect(**dsn_params) as connection:
            with connection.cursor() as cursor:
                stations = upsert_stations(cursor, information["data"]["stations"])
                inserted = insert_readings(cursor, status["data"]["stations"], observed_at)
    except psycopg2.Error as exc:
        LOG.error("database error: %s", exc)
        return 1

    LOG.info(
        "observed_at=%s stations upserted=%d readings inserted=%d",
        observed_at.isoformat(),
        stations,
        inserted,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
