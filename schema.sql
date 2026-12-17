-- Valenbisi collector schema.
-- Source: GBFS v3.0 feed of the JCDecaux "valence" contract (Valenbisi, Valencia).

CREATE TABLE IF NOT EXISTS stations (
    station_id   TEXT PRIMARY KEY,
    name         TEXT        NOT NULL,
    address      TEXT,
    lat          DOUBLE PRECISION NOT NULL,
    lon          DOUBLE PRECISION NOT NULL,
    capacity     INTEGER,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per station and per poll.
--
-- observed_at is the feed's `last_updated`, which this feed stamps at response
-- time, so in practice it marks the snapshot the row belongs to. It is
-- deliberately NOT the station's own `last_reported`: measurement on this feed
-- showed `last_reported` going hours stale while the bike counts kept
-- changing (74 of 278 stations changed between two snapshots ten minutes
-- apart while only one touched `last_reported`), so keying on it would
-- silently drop almost every reading. The station's own timestamp is kept in
-- station_last_reported for reference. ON CONFLICT on this key makes a
-- re-run of the same snapshot a no-op.
CREATE TABLE IF NOT EXISTS station_readings (
    station_id           TEXT        NOT NULL REFERENCES stations (station_id),
    observed_at          TIMESTAMPTZ NOT NULL,
    fetched_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    station_last_reported TIMESTAMPTZ,
    bikes_available      INTEGER     NOT NULL,
    docks_available      INTEGER     NOT NULL,
    bikes_disabled       INTEGER,
    docks_disabled       INTEGER,
    is_installed         BOOLEAN,
    is_renting           BOOLEAN,
    is_returning         BOOLEAN,
    PRIMARY KEY (station_id, observed_at)
);

-- Main access pattern: the recent history of one station, newest first.
CREATE INDEX IF NOT EXISTS station_readings_station_time_idx
    ON station_readings (station_id, observed_at DESC);

-- Secondary pattern: everything collected in a time window, across stations.
CREATE INDEX IF NOT EXISTS station_readings_observed_at_idx
    ON station_readings (observed_at DESC);
