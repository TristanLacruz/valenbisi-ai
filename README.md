# Valenbisi AI — data collector

Collects the live status of the Valenbisi bike-sharing network (Valencia, Spain)
into PostgreSQL every five minutes, building the time series that a demand
prediction model and an LLM assistant will later be built on.

It runs 24/7 on a Raspberry Pi 4 that already hosts another workload, which
shaped most of the decisions below.

## The interesting part: `last_reported` cannot be trusted

The obvious way to key a readings table is by the timestamp the station itself
reports. On this feed that is wrong, and it fails silently.

Measuring two snapshots taken ten minutes apart:

| Observation                                          | Value       |
|------------------------------------------------------|-------------|
| Stations whose bike count changed                     | 74 of 278   |
| Stations whose `last_reported` changed                | 1 of 278    |
| Median age of `last_reported`                         | ~5 hours    |

So the counts move while the station's own timestamp stands still. Keying on
`last_reported` with `ON CONFLICT DO NOTHING` discards almost every reading and
the collector still reports success — the first version of this code inserted
one row where it should have inserted 278.

The table is therefore keyed on `(station_id, observed_at)`, where `observed_at`
comes from the feed's own `last_updated`. The station's timestamp is still
stored, as `station_last_reported`: it is useless as a key but useful for
spotting stations that have genuinely stopped reporting.

## Data source

The JCDecaux GBFS v3.0 feed for the `valence` contract — which is Valencia,
Spain, not Valence, France; the feed identifies itself as Valenbisi with
timezone `Europe/Madrid`. It is open and needs **no API key**:

```
https://api.cyclocity.fr/contracts/valence/gbfs/v3/gbfs.json
```

| Feed                  | Content                                            |
|-----------------------|----------------------------------------------------|
| `station_information` | Static: id, name, address, lat/lon, capacity       |
| `station_status`      | Live: bikes and docks available, station flags     |

`station_status` advertises `ttl: 5`, but the published counts move on the scale
of minutes, so the collector polls every 5 minutes. That is also polite towards
a free public feed.

## Schema

```sql
stations(station_id PK, name, address, lat, lon, capacity, first_seen_at, updated_at)

station_readings(station_id FK, observed_at, fetched_at, station_last_reported,
                 bikes_available, docks_available, bikes_disabled,
                 docks_disabled, is_installed, is_renting, is_returning,
                 PRIMARY KEY (station_id, observed_at))
```

Indexes: `(station_id, observed_at DESC)` for the history of a single station,
`(observed_at DESC)` for whole-network time windows.

Volume: 278 stations x 288 polls a day is roughly 80k rows a day — modest for
PostgreSQL, and the host keeps its data directory on an external disk.

## Design decisions

- **Reuse the existing PostgreSQL instead of a second one in Docker.** The host
  is a 4 GB Raspberry Pi with 512 MB of swap, already running a Chromium-based
  scraper. A second database engine would have cost 150–250 MB of RAM for no
  functional gain, and under memory pressure the kernel's OOM killer does not
  care which project it kills. The collector gets its own database and its own
  role, not a shared one.
- **A systemd `oneshot` service plus a timer, not a long-running loop or a
  container.** The process exists for a second or two every five minutes and
  holds no memory in between. Crash handling, scheduling and logging come from
  systemd rather than from application code.
- **Credentials only in the environment.** `.env` (mode 600, git-ignored) is
  read by systemd through `EnvironmentFile`; nothing is hardcoded.
- **Tolerant parsing.** GBFS v2 and v3 differ in how they express names
  (string vs. list of localized objects) and timestamps (POSIX seconds vs.
  RFC 3339). The collector accepts both, so a feed upgrade does not break it.

## Install

```bash
sudo apt install python3-requests python3-psycopg2   # or: pip install -r requirements.txt

sudo -u postgres createuser --pwprompt valenbisi
sudo -u postgres createdb -O valenbisi -E UTF8 valenbisi

cp .env.example .env && chmod 600 .env    # then fill in PGPASSWORD
psql -h 127.0.0.1 -U valenbisi -d valenbisi -f schema.sql
```

## Run

One snapshot:

```bash
set -a; . ./.env; set +a
python3 collect.py
```

Every 5 minutes:

```bash
sudo cp deploy/valenbisi-collector.* /etc/systemd/system/   # edit YOUR_USER first
sudo systemctl daemon-reload
sudo systemctl enable --now valenbisi-collector.timer

systemctl list-timers valenbisi-collector.timer
journalctl -u valenbisi-collector.service -f
```

## Check

```sql
SELECT count(*) FROM station_readings;
SELECT max(observed_at) FROM station_readings;

-- Recent history of one station
SELECT observed_at, bikes_available, docks_available
FROM station_readings
WHERE station_id = '1'
ORDER BY observed_at DESC
LIMIT 12;
```

## Roadmap

- [x] Collector and schema
- [ ] Read API over the collected data
- [ ] Demand prediction per station and time of day
- [ ] LLM assistant answering questions about the network

## License

MIT — see [LICENSE](LICENSE).
