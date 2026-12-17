"""Raw snapshot storage for the GBFS feeds.

Every poll writes the bytes the feed returned, gzipped and untouched, before
anything is parsed or inserted. The database holds the interpretation of the
data; this directory holds the evidence, so a schema change or a parsing bug
can be replayed against the original payloads instead of losing the history.

Layout, under RAW_DIR (default /mnt/data/valenbisi/raw):

    <feed>/<YYYY>/<MM>/<DD>/<feed>-<YYYYMMDDTHHMMSSZ>.json.gz
    <feed>/.last-sha256        (only for feeds written on change)

The date directories keep any single directory small enough to list, and make
"drop everything older than N days" a cheap operation.
"""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOG = logging.getLogger("valenbisi.rawstore")

DEFAULT_RAW_DIR = "/mnt/data/valenbisi/raw"
DEFAULT_RETENTION_DAYS = 90
HASH_FILE = ".last-sha256"


def raw_dir() -> Path:
    return Path(os.environ.get("RAW_DIR", DEFAULT_RAW_DIR))


def retention_days() -> int:
    """Days of raw snapshots to keep; 0 disables pruning."""
    try:
        return int(os.environ.get("RAW_RETENTION_DAYS", DEFAULT_RETENTION_DAYS))
    except ValueError:
        LOG.warning("RAW_RETENTION_DAYS is not a number, using %d", DEFAULT_RETENTION_DAYS)
        return DEFAULT_RETENTION_DAYS


def snapshot_path(root: Path, feed: str, moment: datetime) -> Path:
    stamp = moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return root / feed / moment.astimezone(timezone.utc).strftime("%Y/%m/%d") / f"{feed}-{stamp}.json.gz"


def write_snapshot(
    root: Path,
    feed: str,
    moment: datetime,
    content: bytes,
    change_key: bytes | None = None,
) -> Path | None:
    """Store one payload. Returns the file written, or None if it was skipped.

    With change_key, the payload is stored only when that key differs from the
    one of the last stored snapshot of this feed. station_information is nearly
    static, so writing it 288 times a day would be 288 copies of the same data —
    but every response carries a fresh `last_updated`, so the raw bytes always
    differ. The caller therefore passes the part that actually matters (the
    `data` section) as the change key, while the bytes stored stay untouched.
    """
    digest = hashlib.sha256(content if change_key is None else change_key).hexdigest()
    hash_file = root / feed / HASH_FILE

    if change_key is not None and hash_file.is_file():
        if hash_file.read_text(encoding="ascii").strip() == digest:
            LOG.debug("%s unchanged, not stored", feed)
            return None

    target = snapshot_path(root, feed, moment)
    target.parent.mkdir(parents=True, exist_ok=True)

    # Write to a temporary name and rename, so a killed process never leaves a
    # truncated .json.gz behind for the replay code to trip over.
    temporary = target.with_suffix(".gz.part")
    with gzip.open(temporary, "wb", compresslevel=6) as handle:
        handle.write(content)
    os.replace(temporary, target)

    hash_file.parent.mkdir(parents=True, exist_ok=True)
    hash_file.write_text(digest + "\n", encoding="ascii")

    LOG.info("stored %s (%d bytes raw -> %d bytes gzipped)", target, len(content), target.stat().st_size)
    return target


def prune(root: Path, max_age_days: int) -> tuple[int, int]:
    """Delete snapshots older than max_age_days. Returns (files, bytes)."""
    if max_age_days <= 0:
        LOG.info("pruning disabled (RAW_RETENTION_DAYS=%d)", max_age_days)
        return (0, 0)
    if not root.is_dir():
        LOG.info("no raw directory at %s, nothing to prune", root)
        return (0, 0)

    cutoff = datetime.now(tz=timezone.utc) - timedelta(days=max_age_days)
    removed_files = 0
    removed_bytes = 0

    # The timestamp in the file name is the one that matters; mtime would be
    # rewritten by a copy or a restore of the directory.
    for path in root.glob("*/*/*/*/*.json.gz"):
        stamp = path.stem.rsplit("-", 1)[-1].removesuffix(".json")
        try:
            moment = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            LOG.warning("unexpected file name, left alone: %s", path)
            continue
        if moment >= cutoff:
            continue
        size = path.stat().st_size
        path.unlink()
        removed_files += 1
        removed_bytes += size

    # Remove the day/month/year directories the deletions emptied.
    for directory in sorted(root.glob("*/*/*/*"), reverse=True) + sorted(
        root.glob("*/*/*"), reverse=True
    ) + sorted(root.glob("*/*"), reverse=True):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()

    LOG.info("pruned %d files older than %d days (%d bytes)", removed_files, max_age_days, removed_bytes)
    return (removed_files, removed_bytes)
