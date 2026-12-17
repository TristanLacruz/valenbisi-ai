#!/usr/bin/env python3
"""Report whether the collector is still producing readings.

One run asks the database for the newest row in station_readings and compares
its age against STALE_AFTER_HOURS. If the data is stale, or the database cannot
be reached at all, the script raises an alert.

The alert always goes to standard error, which under systemd means the journal.
If ALERT_WEBHOOK_URL is set it is also POSTed there as plain text, which works
with ntfy.sh, Gotify, a Slack/Discord webhook and anything else that accepts a
text body.

Exit status reports whether the *check* ran, not whether the data is healthy:
stale data is a successful check with an alert, so a non-zero exit always means
this script itself is broken.
"""

from __future__ import annotations

import logging
import os
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

import psycopg2

LOG = logging.getLogger("valenbisi.healthcheck")

DEFAULT_STALE_AFTER_HOURS = 3.0
WEBHOOK_TIMEOUT = 15


def stale_after_hours() -> float:
    try:
        return float(os.environ.get("STALE_AFTER_HOURS", DEFAULT_STALE_AFTER_HOURS))
    except ValueError:
        LOG.warning("STALE_AFTER_HOURS is not a number, using %s", DEFAULT_STALE_AFTER_HOURS)
        return DEFAULT_STALE_AFTER_HOURS


def send_alert(subject: str, body: str) -> None:
    """Log the alert, and mirror it to a webhook when one is configured."""
    LOG.error("%s: %s", subject, body)

    url = os.environ.get("ALERT_WEBHOOK_URL", "").strip()
    if not url:
        LOG.info("no ALERT_WEBHOOK_URL configured; the alert stays in the journal")
        return

    request = urllib.request.Request(
        url,
        data=f"{subject}\n{body}".encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "Title": subject,  # honoured by ntfy, ignored elsewhere
            "Priority": "high",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=WEBHOOK_TIMEOUT) as response:
            LOG.info("alert delivered to webhook (HTTP %s)", response.status)
    except (urllib.error.URLError, socket.timeout) as exc:
        # The journal already has the alert, so a dead webhook must not turn
        # into a second failure that hides the first one.
        LOG.error("could not deliver the alert to the webhook: %s", exc)


def latest_observation(dsn_params: dict) -> datetime | None:
    with psycopg2.connect(connect_timeout=10, **dsn_params) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT max(observed_at) FROM station_readings")
            return cursor.fetchone()[0]


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    host = os.environ.get("PGHOST", "127.0.0.1")
    dsn_params = {
        "host": host,
        "port": os.environ.get("PGPORT", "5432"),
        "dbname": os.environ["PGDATABASE"],
        "user": os.environ["PGUSER"],
        "password": os.environ["PGPASSWORD"],
    }
    limit = stale_after_hours()

    try:
        newest = latest_observation(dsn_params)
    except psycopg2.Error as exc:
        send_alert(
            "Valenbisi: database unreachable",
            f"The freshness check could not query {dsn_params['dbname']} on {host}: {exc}",
        )
        return 0

    if newest is None:
        send_alert(
            "Valenbisi: no readings at all",
            "station_readings is empty. The collector has never stored a reading.",
        )
        return 0

    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=timezone.utc)
    age_hours = (datetime.now(tz=timezone.utc) - newest).total_seconds() / 3600

    if age_hours > limit:
        send_alert(
            "Valenbisi: collector looks stuck",
            f"The newest reading is {age_hours:.1f} h old ({newest.isoformat()}), "
            f"over the {limit:g} h limit. Check: "
            "systemctl status valenbisi-collector.timer and "
            "journalctl -u valenbisi-collector.service -n 50",
        )
        return 0

    LOG.info(
        "ok: newest reading %s, %.1f h old, limit %g h",
        newest.isoformat(),
        age_hours,
        limit,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
