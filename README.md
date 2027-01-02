# Valenbisi AI

Collects the live status of the Valenbisi bike-sharing network (Valencia, Spain)
into PostgreSQL every five minutes, and serves it over a small read API. This is
the data foundation for a demand prediction model and an LLM assistant.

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

## Raw snapshots

Before anything is parsed, every poll writes the bytes the feed returned,
gzipped and untouched, under `RAW_DIR` (default `/mnt/data/valenbisi/raw`, on
the host's external disk):

```
station_status/2026/12/17/station_status-20261217T170600Z.json.gz
station_information/2026/12/17/station_information-20261217T170600Z.json.gz
```

The database holds the *interpretation* of the feed; this directory holds the
evidence. The `last_reported` mistake above was only diagnosable because two
original payloads were available to compare — with raw snapshots, a future
schema change or parsing bug can be replayed against months of real data
instead of starting the history over.

| | |
|---|---|
| `station_status` | stored every poll — 87 KB of JSON, 3.7 KB gzipped |
| `station_information` | stored only when its `data` section changes |
| Volume | ~1 MB a day, ~380 MB a year |
| Retention | `RAW_RETENTION_DAYS`, default 90 days (`0` keeps everything) |

`station_information` is nearly static, but each response carries a fresh
`last_updated`, so the raw bytes always differ. The change check therefore
compares the `data` section while the file stored stays byte-for-byte what the
feed sent.

## Monitoring

A daily job (`valenbisi-maintenance.timer`, 08:30) does two things: it checks
that the collector is still producing readings, and it prunes raw snapshots
past their retention.

The check reads `max(observed_at)` from `station_readings` and raises an alert
when it is older than `STALE_AFTER_HOURS` (default 3 — that is 36 missed polls,
so a reboot or one failed run never triggers it), when the table is empty, or
when the database cannot be reached at all.

Alerts always go to the systemd journal. Set `ALERT_WEBHOOK_URL` to also POST
them as plain text to ntfy, Gotify, a Slack or Discord webhook, or anything else
that takes a text body:

```bash
journalctl -u valenbisi-maintenance.service --since today
```

There is deliberately no Prometheus and no Grafana: this is one number checked
once a day on a 4 GB host that already runs a browser-based scraper.

## Design decisions

The full reasoning, with the rejected alternatives, is in
[docs/decisions.md](docs/decisions.md). In short:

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
- **Raw before parsed.** The snapshot is written to disk before the insert, so
  a database outage or a parsing bug costs the interpretation of the data, not
  the data.
- **Tolerant parsing.** GBFS v2 and v3 differ in how they express names
  (string vs. list of localized objects) and timestamps (POSIX seconds vs.
  RFC 3339). The collector accepts both, so a feed upgrade does not break it.

## Read API

A FastAPI service over the collected data, read-only — the collector stays the
only writer.

| Endpoint                              | Returns                                   |
|---------------------------------------|-------------------------------------------|
| `GET /health`                         | Row count and age of the latest snapshot   |
| `GET /stations`                       | Every station with its latest reading      |
| `GET /stations/{id}`                  | One station with its latest reading        |
| `GET /stations/{id}/history?hours=24` | Recent readings of one station             |
| `GET /stations/{id}/forecast?minutes=60` | Expected bikes, with its measured error |

Interactive documentation is generated by FastAPI at `/docs`.

```bash
set -a; . ./.env; set +a
uvicorn api:app --host 0.0.0.0 --port 8000
```

It binds to the local network only: there is no authentication and no rate
limiting, so it is not meant to face the internet.

## Forecast, and the model that did not win

The question is how many bikes a station will have in an hour. The answer
shipped here is **persistence** — about as many as it has now — because that is
what won the measurement, and the measurement is the interesting part.

`train.py` builds a weekly profile: for every station, day type (weekday or
weekend) and half hour of the local day, the median number of bikes ever seen
in that slot. 26,496 cells over 276 stations, rebuilt nightly by the
maintenance timer. `evaluate.py` then splits the history by time — never
randomly, since training on Tuesday to predict Monday leaks the answer — into
train, validation (which fixes the one free parameter) and a test window that
nothing is allowed to look at until the end.

Mean absolute error in bikes on the untouched test window, 30 December 2026 to
1 January 2027, about 40,000 station-pairs per horizon:

| Horizon | Persistence | Weekly profile | Profile-corrected persistence |
|---------|-------------|----------------|-------------------------------|
| 15 min  | **0.50**    | 4.12           | 0.50                          |
| 30 min  | **0.80**    | 4.14           | 0.88                          |
| 60 min  | **1.23**    | 4.14           | 1.29                          |
| 2 h     | **1.80**    | 4.15           | 1.81                          |
| 4 h     | 2.61        | 4.17           | **2.54**                      |

The profile loses by a factor of 1.6 at four hours and 8 at fifteen minutes,
and using it to correct
persistence — adding the change the profile expects between now and then,
shrunk by a factor chosen on the validation window — only pays at four hours,
and then by 3%. Choosing persistence or correction per station, instead of
once for the whole city, was tried as well: it fits the validation window and
does not survive the test window.

Why the profile loses: a station's level varies far more between days than
within a day. The median across days is not where the station is today, so the
profile is wrong from the first minute, while persistence starts from the
truth and only decays.

What is not known yet: the data covers 17 December to 1 January, which is
Christmas. There is no commuting in it, and commuting is exactly the signal a
weekly profile exists to capture. The honest statement is that the profile
does not beat persistence *on holiday data*; the test is worth repeating in
late January, which is why `evaluate.py` is a script in the repository and not
a notebook someone ran once.

So the endpoint serves persistence, returns the profile next to it as
`typical_bikes` so a human can see whether now is a normal moment for that
station, and reports `expected_error_bikes`, the measured error at that
horizon. A prediction handed over without its uncertainty is not a useful
prediction.

```bash
set -a; . ./.env; set +a
python3 train.py        # rebuild the profile
python3 evaluate.py     # reproduce the table above
```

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

Daily freshness check, snapshot pruning and model retraining:

```bash
sudo cp deploy/valenbisi-maintenance.* /etc/systemd/system/   # edit YOUR_USER first
sudo systemctl daemon-reload
sudo systemctl enable --now valenbisi-maintenance.timer

sudo systemctl start valenbisi-maintenance.service   # run it once, now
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
- [x] Read API over the collected data
- [x] Raw snapshot archive and a staleness alert
- [x] Demand prediction per station and time of day, and its measurement
- [ ] LLM assistant answering questions about the network
- [ ] Re-run `evaluate.py` on term-time data, and only then reach for a model
      with features (recent trend, neighbouring stations, weather)

## License

MIT — see [LICENSE](LICENSE).
