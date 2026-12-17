#!/usr/bin/env python3
"""Delete raw snapshots older than RAW_RETENTION_DAYS.

Run daily alongside the freshness check. The database keeps the parsed readings
for good; this only bounds the archive of original payloads, whose job is replay
and audit, not long-term storage. Set RAW_RETENTION_DAYS=0 to keep everything.
"""

from __future__ import annotations

import logging
import sys

import rawstore


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    files, size = rawstore.prune(rawstore.raw_dir(), rawstore.retention_days())
    logging.getLogger("valenbisi.prune").info(
        "removed %d files, freed %.1f MiB", files, size / (1024 * 1024)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
