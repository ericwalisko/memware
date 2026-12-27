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
import sys
import time
from collections.abc import Callable
from contextlib import closing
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
from memware.ledger import highest_cited_turn
from memware.residue import FTS_TABLES
from memware.store import BUSY_TIMEOUT_MS, Store

SNAPSHOT_GLOB = "memware-*.db"
_SNAPSHOT_RE = re.compile(r"memware-(\d{8}-\d{6})\.db$")


def _now() -> datetime:
    return datetime.now(UTC)


class InvalidSnapshot(ValueError):
    """A file that is not a complete snapshot: empty, truncated, or not a database."""


def _unusable(path: Path) -> str | None:
    """Why ``path`` cannot serve as a snapshot, or None if it can. Read first and opened second:
    SQLite deletes a log it finds beside a file that is empty or not a database, and beside a
    safety copy that log is all there is."""
    try:
        with path.open("rb") as f:
            if f.read(16) != b"SQLite format 3\0":
                return "it is empty or not a database"
    except OSError as e:
        return str(e)
    try:
        con = sqlite3.connect(str(path))
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                return "it holds no tables"
            verdict = str(con.execute("PRAGMA quick_check(1)").fetchone()[0])
        finally:
            con.close()
    except sqlite3.DatabaseError as e:
        return str(e)
    return None if verdict == "ok" else verdict


def _mend_indexes(path: Path) -> bool:
    """Rebuild the search indexes of a snapshot being made, and say whether it is usable then. They
    hold nothing the tables do not, so damage in one must not stop every backup of a store whose
    turns and beliefs are whole."""
    try:
        with closing(sqlite3.connect(path)) as con, con:
            for table in FTS_TABLES:
                con.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
    except sqlite3.Error:
        return False
    return _unusable(path) is None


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
    """Write a consistent snapshot of the store into ``dest_dir``; return its path.

    Beside it goes the derive watermark of that moment, ``<snapshot>.derive.json``, for
    :func:`restore`. It is read before the copy: a derive finishing in between then leaves it
    low, which re-reads turns rather than skipping them."""
    from memware import derive

    src = Path(store_path).expanduser()
    if not src.exists():
        raise FileNotFoundError(f"no store at {src}")
    dest = private_dir(Path(dest_dir).expanduser())
    # Before the copy is made: an old one as large as the store may be what fills the disk.
    _clear_old(list_partials(dest))
    out = dest / f"memware-{_now().strftime('%Y%m%d-%H%M%S')}.db"
    watermark = derive.stored_watermark(derive.state_path(src)) or 0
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
        if why and not _mend_indexes(tmp):
            raise InvalidSnapshot(f"snapshot of {src} is not usable: {why}")
        tighten(tmp)
        _flush(tmp)
        os.replace(tmp, out)
    finally:
        _discard(tmp)
    state = derive.state_path(out)
    with contextlib.suppress(OSError):  # the snapshot stands; restore copes without this
        derive.save_state(state, {"watermark": watermark})
        tighten(state)
    return out


def _discard(tmp: Path) -> None:
    """Remove a temp database and the files SQLite put beside it. Never raises, which would hide
    the error that led here: Windows refuses while another program has the file open."""
    for suffix in ("", "-journal", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            Path(f"{tmp}{suffix}").unlink()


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
    can hold transcript text, so ``nuke`` deletes them, ``scan`` reads them and the next
    :func:`snapshot` clears old ones."""
    dest = Path(dest_dir).expanduser()
    empty = [p for p in dest.glob(SNAPSHOT_GLOB) if _SNAPSHOT_RE.search(p.name) and not _size(p)]
    return sorted([*dest.glob(".memware-*.mw-tmp*"), *empty])


PARTIAL_KEEP_HOURS = 24.0
"""How long :func:`snapshot` and :func:`restore` leave an unfinished file alone. One this old
belongs to nothing that still runs, on this machine or on another that shares the destination."""


def _clear_old(partials: list[Path]) -> None:
    for p in partials:
        with contextlib.suppress(OSError):  # gone, or held open: the next backup tries again
            if _now().timestamp() - p.stat().st_mtime > PARTIAL_KEEP_HOURS * 3600:
                p.unlink()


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
    and a bounded pile of ~len(keep_days)+1. Returns the deleted paths."""
    snaps = list_snapshots(dest_dir)  # newest first
    if not snaps:
        return []
    now = _now()
    days = sorted(set(int(d) for d in keep_days))
    keep: set[Path] = {snaps[0]}  # always the freshest
    edges = [0.0, *[float(d) for d in days]]
    for lo, hi in pairwise(edges):
        band = [p for p in snaps if lo < _age_days(p, now) <= hi]
        if band:
            keep.add(band[-1])  # oldest in the band (snaps are newest-first) -> promotes forward
    from memware.derive import state_path

    deleted = []
    for p in snaps:
        if p not in keep:  # includes anything older than the largest tier
            p.unlink(missing_ok=True)
            state_path(p).unlink(missing_ok=True)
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


def _query_int(db: Path, read: Callable[[sqlite3.Connection], int | None]) -> int:
    """``read`` over the database at ``db``; 0 when it cannot answer."""
    try:
        with closing(sqlite3.connect(str(db))) as con:
            return read(con) or 0
    except sqlite3.Error:
        return 0


def _issued_turn_ids(db: Path) -> int:
    """The highest turn id the store at ``db`` is known to have issued."""

    def left(con: sqlite3.Connection) -> int | None:
        return con.execute("SELECT max(id) FROM turn").fetchone()[0]  # type: ignore[no-any-return]

    def counted(con: sqlite3.Connection) -> int | None:  # no such table before version 4
        row = con.execute("SELECT seq FROM sqlite_sequence WHERE name='turn'").fetchone()
        return row[0] if row else None

    return max(_query_int(db, read) for read in (left, counted, highest_cited_turn))


def _set_watermark(state: Path, watermark: int) -> None:
    """Write ``watermark`` to the derive state file, keeping the rest of it."""
    from memware import derive

    derive.save_state(state, {**derive.load_state(state), "watermark": watermark})


class RestoreUnfinished(RuntimeError):
    """The snapshot replaced the store, and a step after that failed."""

    def __init__(self, previous: Path, why: Exception) -> None:
        kept = f"The store it replaced is saved in {previous}: keep that file. "
        super().__init__(
            f"the snapshot is in place, but a step after that failed: {why}. "
            f"{kept if previous.exists() else ''}"
            "Once the cause is fixed, `memware stats` finishes the upgrade of the store"
        )


class StoreInUse(RuntimeError):
    """A derive is running on the store a restore would replace."""


RESTORE_WAIT_MS = BUSY_TIMEOUT_MS
"""How long a restore waits for another connection's lock on the store before giving up."""

_LOGS = ("-wal", "-journal")
"""The suffixes of the files beside a store that hold content. Its ``-shm`` is only an index."""


def _temp_beside(path: Path) -> Path:
    return path.with_name(f".{path.name}.{uuid4().hex}.mw-tmp")


def list_restore_partials(store_path: str | os.PathLike[str]) -> list[Path]:
    """What a killed restore left beside the store: temp files as large as the store, which hold
    transcript text. ``nuke`` deletes them, ``scan`` reads them and the next :func:`restore` clears
    old ones."""
    given = Path(store_path).expanduser()
    return sorted(
        {p for s in (given, given.resolve()) for p in s.parent.glob(f".{s.stem}.*.mw-tmp*")}
    )


def _not_damage(e: sqlite3.DatabaseError) -> bool:
    """Whether SQLite failed for a reason outside the store's content, such as a lock or a full
    disk. A restore stops there; a damaged store is what it is for."""
    return isinstance(e, sqlite3.OperationalError) and e.sqlite_errorcode & 0xFF not in (
        sqlite3.SQLITE_ERROR,
        sqlite3.SQLITE_IOERR,
    )


def _set_aside(store: Path, wanted: Path) -> tuple[Path, bool]:
    """Copy the store to ``wanted``, or to a numbered name beside it if that one is taken. Returns
    the copy and whether SQLite could read the store.

    ``VACUUM INTO`` reads through the write-ahead log, where committed rows can sit for as long
    as any connection is open; copying the main file alone leaves them out. A store SQLite cannot
    read is copied byte for byte, with its log. The log is saved before SQLite opens the store,
    since closing the last connection deletes it, and put back afterwards. The vacuum writes to a
    temp name: SQLite deletes a log it finds beside the empty file it is about to fill."""
    copy, n = wanted, 0
    while not create_private(copy):  # never write over an earlier safety copy
        n += 1
        copy = wanted.with_name(f"{wanted.stem}-{n}.db")
    tmp = _temp_beside(copy)
    saved = []
    damaged = False
    try:
        for suffix in _LOGS:
            with contextlib.suppress(FileNotFoundError):  # none, or a last client just closed
                with Path(f"{store}{suffix}").open("rb"):
                    create_private(f"{copy}{suffix}")
                shutil.copyfile(f"{store}{suffix}", f"{copy}{suffix}")
                saved.append(suffix)
        # SQLite reads an empty store as an empty database, and deletes the log beside it.
        damaged = not _size(store) and any(_size(Path(f"{copy}{suffix}")) for suffix in saved)
        if not damaged:
            create_private(tmp)
            with closing(sqlite3.connect(store, timeout=RESTORE_WAIT_MS / 1000)) as con:
                try:
                    con.execute("VACUUM INTO ?", (str(tmp),))
                except sqlite3.DatabaseError as e:
                    if _not_damage(e):
                        raise
                    damaged = True
                    shutil.copyfile(store, copy)
        if damaged:
            for suffix in saved:
                _flush(Path(f"{copy}{suffix}"))
        else:
            for suffix in _LOGS:  # their commits are in the copy, and SQLite would replay them
                Path(f"{copy}{suffix}").unlink(missing_ok=True)
            if _unusable(tmp):  # damage in a search index, or restore would refuse this copy
                _mend_indexes(tmp)
            os.replace(tmp, copy)
        _flush(copy)  # to disk before the store is touched
    except BaseException:
        with contextlib.suppress(OSError):  # a log that cannot go back stays beside the copy
            for suffix in saved if damaged else ():
                if not Path(f"{store}{suffix}").exists():
                    shutil.move(f"{copy}{suffix}", f"{store}{suffix}")
            _discard(copy)
        raise
    finally:
        _discard(tmp)
    for suffix in saved if damaged else ():
        if create_private(f"{store}{suffix}"):
            shutil.copyfile(f"{copy}{suffix}", f"{store}{suffix}")
    return copy, not damaged


def _write_into(snap: Path, store: Path) -> None:
    """Replace the store's contents with the snapshot's through SQLite's backup API: one
    transaction under SQLite's locks, so a failure leaves the store as it was, and a client that
    has it open goes on to read the restored rows."""
    deadline = time.monotonic() + RESTORE_WAIT_MS / 1000

    def give_up(status: int, _remaining: int, _total: int) -> None:
        # Connection.backup retries a locked database for ever unless this raises
        locked = status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        if locked and time.monotonic() >= deadline:
            raise sqlite3.OperationalError(
                "database is locked: close Claude Code and other memware clients, then restore again"
            )

    create_private(store)
    with closing(sqlite3.connect(snap)) as src, closing(sqlite3.connect(store, timeout=0.1)) as dst:
        page_size = "PRAGMA page_size"
        if src.execute(page_size).fetchone() != dst.execute(page_size).fetchone():
            # a database in WAL mode cannot change page size; this raises if a client has it open
            dst.execute("PRAGMA journal_mode=DELETE")
        src.backup(dst, progress=give_up, sleep=0.05)


def _put_in_place(snap: Path, store: Path) -> None:
    """Make ``snap`` the store where there is none, or one SQLite cannot write into. It is built
    under a temp name first, so a failure leaves whatever was there. The old log goes before the
    rename: SQLite would replay it into the new file."""
    tmp = _temp_beside(store)
    try:
        _write_into(snap, tmp)
        _flush(tmp)
        try:
            for suffix in (*_LOGS, "-shm"):
                Path(f"{store}{suffix}").unlink(missing_ok=True)
            os.replace(tmp, store)
        except PermissionError as e:
            if sys.platform != "win32":
                raise
            raise PermissionError(  # Windows deletes no file that is open, the log first of all
                e.errno,
                "a damaged store is in use: close Claude Code and other memware clients, "
                "then restore again",
                str(store),
            ) from e
    finally:
        _discard(tmp)


def restore(snapshot_path: str | os.PathLike[str], store_path: str | os.PathLike[str]) -> Path:
    """Replace the store with a snapshot, after safety-copying the current store aside.
    Returns the path of the safety copy of the previous store (or a note if none existed).

    The derive watermark goes with the ledger: what was derived after the snapshot was taken is
    not in it, so those turns have to be read again. A snapshot with no state beside it (an
    older memware's, or a file copied alone) is taken to reflect the highest turn its beliefs
    cite, and never raises the watermark. Turn ids carry on from the replaced store, so one it
    issued is not issued to other text.

    Raises :class:`InvalidSnapshot` for an empty or broken file, :class:`StoreInUse` while a
    derive runs, and sqlite3.OperationalError when the store stays locked for
    :data:`RESTORE_WAIT_MS`. In each case the store and its watermark are untouched. Raises
    :class:`RestoreUnfinished` when the store was replaced and what follows failed; the watermark
    is then low, so derive reads some turns again."""
    from memware import derive

    snap = Path(snapshot_path).expanduser()
    if not snap.exists():
        raise FileNotFoundError(f"no snapshot at {snap}")
    why = _unusable(snap)
    if why:
        raise InvalidSnapshot(f"{snap} is not a usable snapshot: {why}")
    store = Path(store_path).expanduser()
    private_dir(store.parent)
    _clear_old(list_restore_partials(store))
    backup_of_current = store.with_suffix(f".pre-restore-{_now().strftime('%Y%m%d-%H%M%S')}.db")
    # derive keeps its state beside the path it was given, which may be a link
    state = derive.state_path(store)
    lock = derive.RunLock(state)  # a derive that ends after the restore would write its own mark
    if not lock.acquire():
        raise StoreInUse(f"a derive is running ({lock.path}); restore again when it is done")
    try:
        return _restore_locked(snap, store, backup_of_current, state)
    finally:
        lock.release()


def _restore_locked(snap: Path, store: Path, backup_of_current: Path, state: Path) -> Path:
    """:func:`restore` once the snapshot is checked and no derive can start."""
    from memware import derive

    live = derive.stored_watermark(state)
    saved = derive.stored_watermark(derive.state_path(snap))
    issued = max(live or 0, saved or 0)
    store = store.resolve()  # through a link: SQLite keeps the -wal beside the real file
    readable = False
    if store.exists():
        backup_of_current, readable = _set_aside(store, backup_of_current)
        if readable:  # asked of the copy: opening a damaged store can cost it its log
            issued = max(issued, _issued_turn_ids(backup_of_current))
        if live is not None:  # so that restoring the safety copy takes its watermark back too
            aside = derive.state_path(backup_of_current)
            derive.save_state(aside, {"watermark": live})
            tighten(aside)
    # Only lowered before the store is replaced: a crash in between then has derive read some
    # turns again, where a raised one would have the old store skip them.
    if live is not None:
        reflected = _query_int(snap, highest_cited_turn) if saved is None else saved
        _set_watermark(state, min(live, reflected))
    try:
        if readable:
            try:
                _write_into(snap, store)
            except sqlite3.OperationalError:
                raise  # locked, or out of disk
            except sqlite3.DatabaseError:  # a file cut short by free pages: read, but not written
                readable = False
        if not readable:
            _put_in_place(snap, store)
    except Exception:  # not Ctrl-C, which Python raises once SQLite has committed the copy
        if live is not None:  # the store is as it was, so its watermark is too
            _set_watermark(state, live)
        raise
    try:
        tighten_store(store)
        if issued:
            with Store(store) as restored:  # which upgrades an older memware's snapshot
                restored.reserve_turn_ids(issued)
        if saved is not None:  # the restored ledger reflects exactly this, higher or lower
            _set_watermark(state, saved)
    except (OSError, sqlite3.Error) as e:
        raise RestoreUnfinished(backup_of_current, e) from e
    return backup_of_current
