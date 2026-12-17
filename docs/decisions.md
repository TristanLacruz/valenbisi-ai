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
