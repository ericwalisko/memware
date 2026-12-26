"""Backups: consistent SQLite snapshots with tiered retention, restore, transcript mirror.

Storage-agnostic — a "destination" is just a directory. Point it at a synced folder
(Dropbox, iCloud Drive, Google Drive), an external disk, or a network mount; memware only
writes files there. Snapshots use ``VACUUM INTO`` so a single self-contained file is
captured atomically even while the store is in WAL mode and being written.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import shutil
import sqlite3
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from uuid import uuid4

from memware.fsperm import create_private, private_dir, tighten, tighten_store
from memware.ingest import (
    capture_exclude_patterns,
    default_skip_markers,
    file_contains,
    is_excluded,
    is_no_capture,
    no_capture_paths,
)

SNAPSHOT_GLOB = "memware-*.db"
_SNAPSHOT_RE = re.compile(r"memware-(\d{8}-\d{6})\.db$")


def _now() -> datetime:
    return datetime.now(UTC)


class InvalidSnapshot(ValueError):
    """A file that is not a complete snapshot: empty, truncated, or not a database."""


def _unusable(path: Path) -> str | None:
    """Why ``path`` cannot serve as a snapshot, or None if it can."""
    try:
        con = sqlite3.connect(str(path))
        try:
            # SQLite reads an empty file as an empty database, which passes quick_check.
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                return "it holds no tables"
            verdict = str(con.execute("PRAGMA quick_check(1)").fetchone()[0])
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        return str(e)
    return None if verdict == "ok" else verdict


def _flush(path: Path) -> None:
    """Force ``path`` to the disk. ``VACUUM INTO`` does not, so a power loss just after the rename
    could leave the snapshot's name on a file whose content never arrived."""
    fd = os.open(path, os.O_RDWR)  # Windows flushes only a handle it could write through
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.ENOTSUP):  # a filesystem that has no fsync
            raise
    finally:
        os.close(fd)


def snapshot(store_path: str | os.PathLike[str], dest_dir: str | os.PathLike[str]) -> Path:
    """Write a consistent snapshot of the store into ``dest_dir``; return its path."""
    src = Path(store_path).expanduser()
    if not src.exists():
        raise FileNotFoundError(f"no store at {src}")
    dest = private_dir(Path(dest_dir).expanduser())
    out = dest / f"memware-{_now().strftime('%Y%m%d-%H%M%S')}.db"
    # Built under a name list_snapshots() does not match, and renamed to ``out`` only once it is
    # complete and checked, so a failure never leaves a file that passes for a backup.
    tmp = dest / f".{out.name}.{uuid4().hex}.mw-tmp"
    try:
        create_private(tmp)  # VACUUM INTO fills an empty file and keeps its 0600 (memware.fsperm)
        con = sqlite3.connect(str(src))
        try:
            con.execute("VACUUM INTO ?", (str(tmp),))  # self-contained, WAL-safe
        finally:
            con.close()
        why = _unusable(tmp)
        if why:
            raise InvalidSnapshot(f"snapshot of {src} is not usable: {why}")
        tighten(tmp)
        _flush(tmp)
        os.replace(tmp, out)
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{tmp}{suffix}").unlink(missing_ok=True)
    return out


def list_snapshots(dest_dir: str | os.PathLike[str]) -> list[Path]:
    """Snapshots in ``dest_dir``, newest first (by the timestamp in the filename). An empty file
    under a snapshot's name is not one: see :func:`list_partials`."""
    dest = Path(dest_dir).expanduser()
    if not dest.exists():
        return []
    snaps = [p for p in dest.glob(SNAPSHOT_GLOB) if _SNAPSHOT_RE.search(p.name) and _size(p)]
    return sorted(snaps, key=lambda p: p.name, reverse=True)


def _size(p: Path) -> int:
    """Bytes in ``p``; 0 when it is gone, as when another process just pruned it."""
    try:
        return p.stat().st_size
    except FileNotFoundError:
        return 0


def list_partials(dest_dir: str | os.PathLike[str]) -> list[Path]:
    """What is left of snapshots that never finished: the temp files of a killed process, which runs
    no cleanup, and the empty ``memware-*.db`` an older memware left when it failed. The temp files
    can hold transcript text, so ``nuke`` deletes them, ``scan`` reads them and
    :func:`apply_retention` clears old ones."""
    dest = Path(dest_dir).expanduser()
    empty = [p for p in dest.glob(SNAPSHOT_GLOB) if _SNAPSHOT_RE.search(p.name) and not _size(p)]
    return sorted([*dest.glob(".memware-*.mw-tmp*"), *empty])


PARTIAL_KEEP_HOURS = 24.0
"""How long :func:`apply_retention` leaves an unfinished snapshot alone. One this old belongs to no
running backup, on this machine or on another that shares the destination."""


def _stamp(p: Path) -> datetime:
    m = _SNAPSHOT_RE.search(p.name)
    assert m
    return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=UTC)


def newest_age_hours(dest_dir: str | os.PathLike[str]) -> float | None:
    """Hours since the newest snapshot in ``dest_dir``, or None if there are none."""
    snaps = list_snapshots(dest_dir)
    if not snaps:
        return None
    return (_now().timestamp() - _stamp(snaps[0]).timestamp()) / 3600.0


def _age_days(p: Path, now: datetime) -> float:
    return (now.timestamp() - _stamp(p).timestamp()) / 86400.0


def apply_retention(dest_dir: str | os.PathLike[str], keep_days: list[int]) -> list[Path]:
    """Promotion retention: since we only ever *create* fresh snapshots, a snapshot must be
    allowed to **age forward** into the next tier rather than be pruned between tiers.

    Bands are the contiguous intervals ``(0, d0], (d0, d1], …`` for sorted ``keep_days``
    (default 1,3,7,14). We keep the newest snapshot overall (tomorrow's ~1-day-old) and the
    *oldest* snapshot in each band — the oldest is the one on the leading edge, so as days
    pass it crosses into the next band and stays kept, i.e. the same file serves as the ~1-,
    then ~3-, ~7-, ~14-day-old. Everything else, and anything older than the largest tier,
    is pruned. Result: always a ~1-day-old, roughly one per tier (they drift; that's fine),
    and a bounded pile of ~len(keep_days)+1. Unfinished snapshots (:func:`list_partials`) go once
    they are :data:`PARTIAL_KEEP_HOURS` old. Returns the deleted paths."""
    now = _now()
    deleted = []
    for p in list_partials(dest_dir):
        with contextlib.suppress(OSError):  # gone, or held open: the next backup tries again
            if now.timestamp() - p.stat().st_mtime > PARTIAL_KEEP_HOURS * 3600:
                p.unlink()
                deleted.append(p)
    snaps = list_snapshots(dest_dir)  # newest first
    if not snaps:
        return deleted
    days = sorted(set(int(d) for d in keep_days))
    keep: set[Path] = {snaps[0]}  # always the freshest
    edges = [0.0, *[float(d) for d in days]]
    for lo, hi in pairwise(edges):
        band = [p for p in snaps if lo < _age_days(p, now) <= hi]
        if band:
            keep.add(band[-1])  # oldest in the band (snaps are newest-first) -> promotes forward
    for p in snaps:
        if p not in keep:  # includes anything older than the largest tier
            p.unlink(missing_ok=True)
            deleted.append(p)
    return deleted


class MirrorResult:
    """What ``mirror_transcripts`` did: files copied, files it had to leave for next time, and
    files it must never copy.

    ``skipped`` is a list of ``(target, reason)`` — the run does not abort on one bad file.
    ``excluded_no_capture``, ``excluded_glob`` and ``excluded_marker`` are the source transcripts
    left out because they are on the no-capture list, match a ``capture.exclude`` pattern, or
    carry a skip marker; a transcript is counted under the first of those it meets. ``seen`` is
    every transcript the mirror looked at, so a share can be read off it. ``left_in_backup``
    holds the copies of excluded transcripts that an earlier run already made; the mirror
    reports them and never deletes them."""

    __slots__ = (
        "copied",
        "excluded_glob",
        "excluded_marker",
        "excluded_no_capture",
        "left_in_backup",
        "seen",
        "skipped",
    )

    def __init__(self) -> None:
        self.copied = 0
        self.seen = 0
        self.skipped: list[tuple[Path, str]] = []
        self.excluded_no_capture: list[Path] = []
        self.excluded_glob: list[Path] = []
        self.excluded_marker: list[Path] = []
        self.left_in_backup: list[Path] = []

    def __int__(self) -> int:  # the pre-0.3.1 return type was the copied count
        return self.copied


def mirror_transcripts(
    src_root: str | os.PathLike[str], dest_dir: str | os.PathLike[str]
) -> MirrorResult:
    """Copy new/changed ``*.jsonl`` transcripts from ``src_root`` into ``dest_dir`` (additive,
    never deletes — an append-only archive that outlives the OS's own transcript cleanup).

    Two rules, both learned from a synced destination (Dropbox, 2026-09-04 → 09-08, five
    nightly runs in a row died here):

    1. The target is never opened for writing. A synced folder evicts files it has already
       uploaded to "dataless" placeholders, and opening one of those for write makes the
       sync engine materialise it first, which fails with ``EDEADLK`` (errno 11 on macOS) roughly
       half the time. So the copy goes to a temp file beside the target and is renamed
       over it — ``os.replace`` swaps the directory entry and never touches the old bytes.
    2. One file that cannot be written is skipped and reported, not raised. A mirror is
       best-effort and retried on every run; the snapshot that ran before it is the thing
       that must not be lost, and an exception here used to take the whole ``backup`` exit
       code (and the cron that reads it) down with it.

    A transcript that sync would never index is never copied either: one on the no-capture
    list or in a listed session's subagent directory, one whose resolved path matches a
    ``capture.exclude`` pattern, or one whose head carries a skip marker. The destination is
    often a synced folder, which is further from the machine than the store is.
    """
    src = Path(src_root).expanduser()
    dest = (Path(dest_dir).expanduser()) / "transcripts"
    result = MirrorResult()
    if not src.exists():
        return result
    listed = no_capture_paths()
    patterns = capture_exclude_patterns()
    markers = default_skip_markers()
    for f in src.rglob("*.jsonl"):
        rel = f.relative_to(src)
        target = dest / rel
        result.seen += 1
        try:
            if listed and is_no_capture(f.resolve(), listed):
                excluded: list[Path] | None = result.excluded_no_capture
            elif patterns and is_excluded(f.resolve(), patterns):
                excluded = result.excluded_glob
            elif markers and file_contains(f, markers):
                excluded = result.excluded_marker
            else:
                excluded = None
            if excluded is not None:
                excluded.append(f)
                if target.exists():
                    result.left_in_backup.append(target)
                continue
            if (
                target.exists()
                and target.stat().st_mtime >= f.stat().st_mtime
                and target.stat().st_size == f.stat().st_size
            ):
                continue
            private_dir(target.parent)
            tmp = target.with_name(f".{target.name}.mw-tmp")
            try:
                shutil.copy2(f, tmp)
                tighten(tmp)
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
            result.copied += 1
        except OSError as e:
            result.skipped.append((target, f"{e.strerror or e} (errno {e.errno})"))
    return result


def restore(snapshot_path: str | os.PathLike[str], store_path: str | os.PathLike[str]) -> Path:
    """Replace the store with a snapshot, after safety-copying the current store aside.
    Returns the path of the safety copy of the previous store (or a note if none existed).
    Raises :class:`InvalidSnapshot`, with the store untouched, for an empty or broken file."""
    snap = Path(snapshot_path).expanduser()
    if not snap.exists():
        raise FileNotFoundError(f"no snapshot at {snap}")
    why = _unusable(snap)
    if why:
        raise InvalidSnapshot(f"{snap} is not a usable snapshot: {why}")
    store = Path(store_path).expanduser()
    private_dir(store.parent)
    backup_of_current = store.with_suffix(f".pre-restore-{_now().strftime('%Y%m%d-%H%M%S')}.db")
    if store.exists():
        shutil.copy2(store, backup_of_current)
        tighten(backup_of_current)
    for suffix in ("-wal", "-shm"):
        Path(str(store) + suffix).unlink(missing_ok=True)  # drop stale WAL of the old store
    shutil.copy2(snap, store)
    tighten_store(store)  # a snapshot an older memware wrote is 0644, and copy2 keeps its mode
    return backup_of_current
