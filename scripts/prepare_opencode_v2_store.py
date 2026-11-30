#!/usr/bin/env python3
"""Take an SQLite snapshot into a new private XDG data directory for OpenCode V2."""

import argparse
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def prepare(source: Path, target: Path) -> None:
    """Copy the native database with its committed WAL, leaving the source intact."""
    origin = (source.expanduser().resolve() / "opencode" / "opencode.db")
    if not origin.is_file():
        raise ValueError("source XDG data directory does not contain opencode/opencode.db")
    # Create exclusively and keep any failed snapshot off the worker PATH.
    target = target.expanduser()
    target.mkdir(mode=0o700)
    destination = target / "opencode"
    destination.mkdir(mode=0o700)
    dest = destination / "opencode.db"
    fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    deadline = time.monotonic() + 300

    def progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError("OpenCode native snapshot exceeded 300 seconds")

    with (
        closing(sqlite3.connect(origin.as_uri() + "?mode=ro", uri=True, timeout=5)) as reader,
        closing(sqlite3.connect(dest, timeout=5)) as writer,
    ):
        reader.backup(writer, pages=256, progress=progress)
        if writer.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise sqlite3.DatabaseError("OpenCode native snapshot failed its integrity check")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="source XDG data home")
    parser.add_argument("target", type=Path, help="new private XDG data home")
    args = parser.parse_args()
    try:
        prepare(args.source, args.target)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"OpenCode snapshot failed: {exc}\n")
    print("OpenCode native snapshot validated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
