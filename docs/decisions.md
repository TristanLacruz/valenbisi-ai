# Decision log

Why this project is built the way it is. Each entry states the decision, the
alternatives that were rejected, and the reason.

---

## 1. Host: an existing Raspberry Pi 4, not a cloud VM

**Decision.** Run the collector and the API on a Raspberry Pi 4 (4 GB RAM) that
is already up 24/7 for another project.

**Rejected.** A small cloud instance.

**Why.** The workload is one HTTP request every five minutes and a few hundred
rows of inserts; it does not justify a recurring bill. The constraint this
creates — 4 GB of RAM shared with a Chromium-based scraper, and only 512 MB of
swap — is what drives decisions 2 and 3.

---

## 2. Database: reuse the existing PostgreSQL, not a second instance

**Decision.** Create a dedicated database and a dedicated role on the
PostgreSQL 15 instance already installed on the host.

**Rejected.** A `postgres` container in Docker on a second port.

**Why.** A second engine would have cost 150–250 MB of RAM for no functional
gain. On a host with 512 MB of swap, that matters: under memory pressure the
kernel's OOM killer does not pick the least important process, so adding memory
pressure endangers the unrelated project on the same machine. Reusing the
instance also means the existing nightly dump covers the new data from day one.

**Trade-off accepted.** The two projects share an engine, so a PostgreSQL
restart affects both. They do not share a database or a role.

---

## 3. Scheduling: systemd `oneshot` + timer, not a loop or a container

**Decision.** The collector performs one fetch-and-store cycle and exits.
A systemd timer runs it every five minutes.

**Rejected.** A long-running Python process with `time.sleep(300)`, or a
container with a restart policy.

**Why.** The process holds memory only for the second or two it needs, instead
of permanently. Crash handling, scheduling, logging and boot ordering come from
systemd rather than from application code, which means less code to get wrong.

---

## 4. Reading key: the feed's `last_updated`, not the station's `last_reported`

**Decision.** `station_readings` is keyed on `(station_id, observed_at)`, where
`observed_at` is the feed's `last_updated`.

**Rejected.** Keying on the station's own `last_reported`, which is the
intuitive choice and was the first implementation.

**Why.** It does not work on this feed, and it fails silently. Measuring two
snapshots ten minutes apart:

| Observation                            | Value     |
|----------------------------------------|-----------|
| Stations whose bike count changed       | 74 of 278 |
| Stations whose `last_reported` changed  | 1 of 278  |
| Median age of `last_reported`           | ~5 hours  |

With `ON CONFLICT DO NOTHING`, keying on `last_reported` means almost every
reading is discarded while the collector still logs success. The first run of
the first implementation inserted 1 row where it should have inserted 278.

`last_reported` is still stored, as `station_last_reported`: it is useless as a
key but useful for detecting stations that have genuinely stopped reporting.

**Lesson.** A deduplication key is a claim about the data. This one was tested
against two real snapshots rather than assumed from the specification.

---

## 5. Granularity: one row per station per poll

**Decision.** Store every station at every poll, roughly 80k rows a day.

**Rejected.** Storing only changes, i.e. a row only when a station's counts
differ from its previous reading.

**Why.** Change-only storage is smaller but ambiguous: a missing row could mean
"unchanged" or "the collector was down". For a dataset that will train a
prediction model, knowing that a measurement was actually taken is worth more
than the saved disk. 80k rows a day is modest for PostgreSQL, and the host's
data directory sits on an external 3.6 TB disk.

---

## 6. API: read-only, and separate from the collector

**Decision.** `api.py` only reads. The collector stays the single writer.

**Rejected.** One service doing both.

**Why.** They have different failure modes and different lifetimes: the
collector is a short batch job that must not be blocked by an HTTP request, and
the API must keep answering while a collector run fails. Keeping the write path
in one place also means there is exactly one piece of code to reason about when
the data looks wrong.

---

## 7. API: a bounded connection pool

**Decision.** `ThreadedConnectionPool` with at most 4 connections.

**Rejected.** A connection per request.

**Why.** The PostgreSQL instance is shared with another project and allows 100
connections in total. An unbounded API could exhaust them and take the other
project down with it. Four is enough for a read API on a 4-core Pi.

---

## 8. API: current state via `LEFT JOIN LATERAL`

**Decision.** Fetch the latest reading per station with a lateral subquery
ordered by `observed_at DESC LIMIT 1`.

**Rejected.** A window function (`row_number() OVER (PARTITION BY ...)`), or
a separate "latest reading" table kept up to date by the collector.

**Why.** The lateral form uses the `(station_id, observed_at DESC)` index
directly and reads 278 index entries instead of scanning the whole history,
which a window function would do. A cache table would be faster still, but it
adds a second write path that can drift from the readings — see decision 6.

---

## 9. Dependencies: Debian packages, not pip

**Decision.** Install `python3-fastapi`, `python3-uvicorn` and
`python3-psycopg2` from Debian's repositories, pinning the project to
FastAPI 0.92 / Pydantic 1.10.

**Rejected.** A virtualenv with current FastAPI and Pydantic v2.

**Why.** Pydantic v2's core is compiled Rust, and prebuilt wheels for this
32-bit ARM userland are not generally available, so pip would have to compile it
on the Pi. The API uses only plain models and query validation, which behave the
same in both versions. `requirements.txt` documents the pip route for anyone
running this on a normal machine.

---

## 10. Exposure: local network only

**Decision.** The API binds to the host's LAN address and is not published to
the internet. No reverse proxy entry, no port forwarding.

**Why.** It has no authentication and no rate limiting, and it reads a database
that shares an engine with another project. Publishing it would require both,
which is work that buys nothing until there is something to show publicly.

---

## 11. A raw snapshot layer next to the database

**Decision.** Every poll writes the bytes the feed returned, gzipped and
unmodified, to `RAW_DIR` before anything is parsed or inserted. The database
schema is unchanged.

**Rejected.** Storing a `jsonb` copy of the payload in PostgreSQL, or trusting
the parsed tables as the only record.

**Why.** The parsed tables are an *interpretation* of the feed: a choice of
which fields matter and what they mean. Decision 4 is proof that such a choice
can be wrong, and it was only diagnosable because two original payloads could be
compared. With an archive, a parsing fix or a new column can be backfilled
against months of real traffic; without one, the history restarts from the day
the bug was found. For a project whose point is to train a model on its own
data, that history is the asset.

A `jsonb` column was rejected because it would put 87 KB of mostly duplicated
text per poll into the same tablespace that serves queries, inflating the table,
its backups and the nightly dump. Files on the external 3.6 TB disk cost
3.7 KB per snapshot gzipped (~1 MB a day) and are never read by the query path.

**Why raw first, insert second.** The order is the point: if the insert fails,
the payload is already safe and the run can be replayed. A failed archive write
is logged and does not block the insert — losing the archive copy is bad, losing
the reading as well would be worse — but the run then exits non-zero so systemd
records it as failed.

---

## 12. Snapshot layout: one gzip file per feed per poll, in date directories

**Decision.** `<feed>/<YYYY>/<MM>/<DD>/<feed>-<timestamp>Z.json.gz`, written to a
temporary name and renamed into place. `station_status` every poll;
`station_information` only when its `data` section changes.

**Rejected.** One file per day holding appended JSON lines; a single flat
directory; writing both feeds into one combined envelope.

**Why.** Date directories keep any directory to ~288 entries, which makes both
listing and "delete everything older than N days" cheap, with no index to
maintain. One file per response keeps each snapshot exactly what the server
sent, which an appended or combined format would not: a file that is byte-for-
byte the HTTP response can be replayed through the same parser as a live fetch.
The rename makes a killed process impossible to distinguish from one that never
started, instead of leaving a truncated `.gz`.

`station_information` is nearly static, but every response carries a fresh
`last_updated`, so its raw bytes always differ and a naive content hash would
store 288 copies of the same 278 stations each day. The change check hashes the
`data` section only; the file stored is still the untouched response.

**Retention.** `RAW_RETENTION_DAYS`, default 90, pruned by file name rather than
mtime — a copy or a restore of the directory rewrites mtime, the name is the
measurement time. `0` disables pruning. The disk has 3.3 TB free and the archive
grows by ~380 MB a year, so the cap is hygiene, not necessity: the point is that
the project does not quietly fill someone else's disk.

---

## 13. Monitoring: one daily check and a log line, not a metrics stack

**Decision.** A daily systemd timer runs two short scripts: `healthcheck.py`
compares `max(observed_at)` against `STALE_AFTER_HOURS` (default 3) and raises
an alert if the data is stale, missing, or the database is unreachable;
`prune_raw.py` then applies the retention above. Alerts go to the journal, and
to `ALERT_WEBHOOK_URL` as plain text when one is configured.

**Rejected.** Prometheus plus Grafana, or an Alertmanager; and a mail-based
alert.

**Why.** The entire question being asked is "has a row arrived recently", which
is one query. Prometheus, an exporter and Grafana would cost several hundred MB
of RAM on a 4 GB host with 512 MB of swap, to watch a single number — the same
reasoning as decision 2. Mail was not an option either: the host has no MTA and
no mail credentials, and installing one to send a yearly alert is more moving
parts than the alert is worth. The journal is already collected, rotated and
searchable, so it is the default sink; a webhook is one optional environment
variable for the day a phone notification is wanted.

**Threshold.** Three hours is 36 missed polls at a five-minute cadence. A
reboot, a transient feed error or one failed run stays well inside it, so the
alert means something is actually wrong — an alert that cries wolf is worse than
no alert, because it trains its reader to ignore it.

**Exit status.** The check exits 0 after alerting. Its exit code reports whether
the *check* ran, not whether the data is healthy, so a failed unit always means
the monitoring itself is broken — never a condition it was built to report.

**Why both jobs on one unit.** Two `ExecStart=` lines on one `oneshot` service
rather than two timers: each script does one thing, and systemd composes them,
which is one unit to enable and one journal to read on a host where every unit
is a thing to remember.

## 14. Forecast: ship the predictor that won, not the one that sounds better

**Decision.** `GET /stations/{id}/forecast` serves persistence — the station
will have about as many bikes as it has now — and reports the mean absolute
error measured for that horizon. The weekly profile is still trained nightly
and returned alongside as context, but it is not the prediction.

**Rejected.** Serving the weekly profile, or a blend of profile and current
reading, which is what a portfolio project is expected to show.

**Why.** It loses. On the held-out window the profile's error is 4.1 bikes at
every horizon against persistence's 0.5 to 2.6, and the blend beats
persistence only at four hours and only by 3%. A station's level moves more
between days than within a day, so a median across days starts out wrong,
while persistence starts from the truth. Shipping the profile anyway would
have meant publishing a number I had already measured to be worse, and the one
thing this project cannot afford is a prediction nobody checked.

The caveat is written in the README rather than buried: the history is
Christmas fortnight, which contains no commuting, and commuting is the signal
a weekly profile exists for. `evaluate.py` is committed so the same test can
be re-run in term time, and the decision revisited on numbers.

## 15. Evaluation: split by time, and keep a window nobody has looked at

**Decision.** `evaluate.py` cuts the history into train, validation and test by
time. The profile is built on train only; the one free parameter is chosen on
validation; the test window is scored once, at the end.

**Rejected.** A random train/test split, and choosing the parameter on the
same window used to report the result.

**Why.** A random split over a time series puts 00:05 in train and 00:10 in
test, which is close to handing the model the answer — the reported error would
look excellent and mean nothing. Tuning on the reported window is the same
mistake more slowly: the per-station choice of predictor, for instance, looked
like a win on validation and did not survive the test window. That negative
result only exists because the test window was held back.
