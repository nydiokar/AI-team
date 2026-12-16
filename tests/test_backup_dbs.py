"""Operational DB backup script (scripts/backup/backup_dbs.sh).

Runs the real script against throwaway SQLite files in tmp_path: snapshots are
consistent, verified, compressed, checksummed and published atomically; a
corrupt source fails loudly without publishing a bad copy; retention keeps the
newest N runs plus one per day for M days.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

REPO: Path = Path(__file__).resolve().parent.parent
SCRIPT: Path = REPO / "scripts" / "backup" / "backup_dbs.sh"
DB_NAMES: tuple[str, ...] = ("mesh.db", "quota_windows.db")


def _make_db(path: Path, rows: int) -> None:
    conn: sqlite3.Connection = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    conn.executemany("INSERT INTO t (v) VALUES (?)", [(f"row{i}",) for i in range(rows)])
    conn.commit()
    conn.close()


def _run(src: Path, dest: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    env: dict[str, str] = {
        **os.environ,
        "AI_TEAM_DB_SOURCE_DIR": str(src),
        "AI_TEAM_BACKUP_DIR": str(dest),
        **extra,
    }
    return subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60
    )


@pytest.fixture
def src(tmp_path: Path) -> Path:
    d: Path = tmp_path / "state"
    d.mkdir()
    for name in DB_NAMES:
        _make_db(d / name, rows=50)
    return d


def test_snapshot_round_trips_and_is_checksummed(src: Path, tmp_path: Path) -> None:
    dest: Path = tmp_path / "backups"
    dest.mkdir(mode=0o755)
    res = _run(src, dest)
    assert res.returncode == 0, res.stderr

    assert dest.stat().st_mode & 0o777 == 0o700
    latest: str = (dest / "LATEST").read_text().strip()
    snap: Path = dest / "snapshots" / latest
    assert sorted(p.name for p in snap.iterdir()) == [
        "SHA256SUMS",
        "mesh.db.zst",
        "quota_windows.db.zst",
    ]

    sums: dict[str, str] = {
        line.split()[1]: line.split()[0] for line in (snap / "SHA256SUMS").read_text().splitlines()
    }
    for name in DB_NAMES:
        blob: Path = snap / f"{name}.zst"
        assert sums[blob.name] == hashlib.sha256(blob.read_bytes()).hexdigest()
        restored: Path = tmp_path / f"restored-{name}"
        subprocess.run(["zstd", "-q", "-d", str(blob), "-o", str(restored)], check=True)
        conn: sqlite3.Connection = sqlite3.connect(restored)
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone() == (50,)
        conn.close()
    assert not any((dest / ".tmp").iterdir())


def test_corrupt_source_fails_and_publishes_nothing_for_it(src: Path, tmp_path: Path) -> None:
    (src / "quota_windows.db").write_bytes(b"not a sqlite database" * 100)
    for side in ("-wal", "-shm"):
        (src / f"quota_windows.db{side}").unlink(missing_ok=True)
    dest: Path = tmp_path / "backups"
    res = _run(src, dest)
    assert res.returncode != 0
    snaps: list[Path] = list((dest / "snapshots").iterdir())
    assert len(snaps) == 1
    assert not (snaps[0] / "quota_windows.db.zst").exists()
    assert (snaps[0] / "mesh.db.zst").exists()


def test_missing_source_db_fails(src: Path, tmp_path: Path) -> None:
    (src / "mesh.db").unlink()
    res = _run(src, tmp_path / "backups")
    assert res.returncode != 0


def test_retention_keeps_recent_and_one_per_day(src: Path, tmp_path: Path) -> None:
    dest: Path = tmp_path / "backups"
    snaps: Path = dest / "snapshots"
    # 3 runs/day over 5 old days, oldest first.
    old: list[str] = [f"202001{d:02d}T{h:02d}00Z" for d in range(1, 6) for h in (1, 9, 17)]
    for name in old:
        (snaps / name).mkdir(parents=True)
    res = _run(src, dest, AI_TEAM_BACKUP_KEEP_RECENT="2", AI_TEAM_BACKUP_KEEP_DAILY="3")
    assert res.returncode == 0, res.stderr

    kept: list[str] = sorted(p.name for p in snaps.iterdir())
    new: str = (dest / "LATEST").read_text().strip()
    # Recent 2 = new run + 20200105T1700Z; daily 3 = the newest run of each of
    # the 3 newest days (today, 0105, 0104); everything else is pruned.
    assert kept == sorted([new, "20200105T1700Z", "20200104T1700Z"])


def test_pin_goes_to_archive_and_survives_retention(src: Path, tmp_path: Path) -> None:
    dest: Path = tmp_path / "backups"
    env: dict[str, str] = {"AI_TEAM_BACKUP_KEEP_RECENT": "1", "AI_TEAM_BACKUP_KEEP_DAILY": "1"}
    pin = subprocess.run(
        ["bash", str(SCRIPT), "--pin", "pre-prune"],
        env={
            **os.environ,
            "AI_TEAM_DB_SOURCE_DIR": str(src),
            "AI_TEAM_BACKUP_DIR": str(dest),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert pin.returncode == 0, pin.stderr
    archived: list[Path] = list((dest / "archive").iterdir())
    assert len(archived) == 1 and archived[0].name.endswith("-pre-prune")
    assert (archived[0] / "mesh.db.zst").exists() and (archived[0] / "SHA256SUMS").exists()
    assert not (dest / "LATEST").exists()

    for _ in range(2):
        assert _run(src, dest, **env).returncode == 0
    assert [p.name for p in (dest / "archive").iterdir()] == [archived[0].name]


def test_raw_copy_staged_in_scratch_and_cleaned(src: Path, tmp_path: Path) -> None:
    scratch: Path = tmp_path / "shm"
    scratch.mkdir()
    res = _run(src, tmp_path / "backups", AI_TEAM_BACKUP_SCRATCH=str(scratch))
    assert res.returncode == 0, res.stderr
    assert list(scratch.iterdir()) == []


def test_bad_label_rejected(src: Path, tmp_path: Path) -> None:
    res = subprocess.run(
        ["bash", str(SCRIPT), "--pin", "../evil"],
        env={
            **os.environ,
            "AI_TEAM_DB_SOURCE_DIR": str(src),
            "AI_TEAM_BACKUP_DIR": str(tmp_path / "b"),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode == 2


def test_optional_db_skipped_when_absent_and_included_when_present(
    src: Path, tmp_path: Path
) -> None:
    dest: Path = tmp_path / "backups"
    res = _run(src, dest)
    assert res.returncode == 0, res.stderr
    first: Path = dest / "snapshots" / (dest / "LATEST").read_text().strip()
    assert not (first / "quota_archive.db.zst").exists()

    _make_db(src / "quota_archive.db", rows=5)
    res = _run(src, dest)
    assert res.returncode == 0, res.stderr
    second: Path = dest / "snapshots" / (dest / "LATEST").read_text().strip()
    assert (second / "quota_archive.db.zst").exists()


def test_db_list_override(src: Path, tmp_path: Path) -> None:
    dest: Path = tmp_path / "backups"
    (src / "mesh.db").unlink()
    res = _run(src, dest, AI_TEAM_BACKUP_DBS="quota_windows.db")
    assert res.returncode == 0, res.stderr
    snap: Path = dest / "snapshots" / (dest / "LATEST").read_text().strip()
    assert sorted(p.name for p in snap.iterdir()) == ["SHA256SUMS", "quota_windows.db.zst"]
