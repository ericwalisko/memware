"""A turn id is never used twice: the derive watermark and every ``/turn/<id>`` pointer rely
on it."""

from __future__ import annotations

import contextlib
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from memware import backup as bk
from memware import derive as md
from memware.cli import main
from memware.passage import index_turn
from memware.store import SCHEMA, SCHEMA_VERSION, Store


def _add(s: Store, seq: int, text: str) -> int:
    cur = s.conn.execute(
        "INSERT INTO turn(session,seq,role,text,source,harness) VALUES ('s',?,'user',?,'f','x')",
        (seq, text),
    )
    return int(cur.lastrowid or 0)


def _derived_to(db: Path, watermark: int) -> None:
    md.save_state(md.state_path(db), {"watermark": watermark, "runs": 1, "last_run": None})


def _watermark(db: Path) -> int:
    return int(md.load_state(md.state_path(db))["watermark"])


def _version_3_store(db: Path, texts: list[str], *, cites: int | None = None) -> None:
    conn = sqlite3.connect(db, isolation_level=None)
    conn.executescript(SCHEMA.replace(" AUTOINCREMENT", ""))  # the turn table version 3 had
    for n, text in enumerate(texts, 1):
        conn.execute(
            "INSERT INTO turn(id,session,seq,role,text,source,harness) "
            "VALUES (?,'s',?,'user',?,'f','x')",
            (n, n, text),
        )
        index_turn(conn, n, text)
    if cites is not None:
        conn.execute(
            "INSERT INTO belief(key,subject,relation,value,valid_from,recorded_at,source) "
            "VALUES ('k','a','b','c','2026-01-01','2026-01-01',?)",
            (md.source_pointer("s", cites),),
        )
    conn.execute("PRAGMA user_version = 3")
    conn.close()


def test_new_evidence_after_a_tail_delete_is_pending_and_old_pointers_stay_dead(tmp_path: Path):
    db = tmp_path / "s.db"
    with Store(db) as s:
        ids = [_add(s, n, f"turn {n}") for n in (1, 2, 3)]
        _derived_to(db, ids[-1])
        s.conn.execute("DELETE FROM turn WHERE id IN (?,?)", (ids[1], ids[2]))
    with Store(db) as s:  # the high-water mark outlives the connection
        new = _add(s, 4, "replacement evidence")
        assert md.turns_since(s.conn, _watermark(db), "all") == 1
        assert new not in ids


def test_a_version_3_store_keeps_its_rows_and_starts_past_every_id_it_issued(tmp_path: Path):
    db = tmp_path / "v3.db"
    _version_3_store(db, ["one", "two", "three"])
    _derived_to(db, 7)  # turns 4-7 were derived, then deleted
    with Store(db) as s:
        rows = s.conn.execute("SELECT id, text FROM turn ORDER BY id").fetchall()
        assert [tuple(r) for r in rows] == [(1, "one"), (2, "two"), (3, "three")]
        names = {r[0] for r in s.conn.execute("SELECT name FROM sqlite_master")}
        assert {"turn_session_idx", "turn_ad_passages"} <= names and "turn_new" not in names
        assert s.conn.execute("SELECT count(*) FROM passage").fetchone()[0] == 3
        s.conn.execute("DELETE FROM turn WHERE id=3")
        assert s.conn.execute("SELECT count(*) FROM passage").fetchone()[0] == 2
        s.scrub()  # VACUUM keeps the sequence
        assert _add(s, 8, "next") == 8


def test_a_cited_id_is_not_reissued_even_when_no_turn_is_left(tmp_path: Path):
    db = tmp_path / "v3.db"
    _version_3_store(db, [], cites=9)
    with Store(db) as s:
        assert _add(s, 1, "first") == 10


def test_an_older_memware_opening_an_upgraded_store_still_reuses_no_id(tmp_path: Path):
    """Two installs can share a store. The older one finds its tables there and changes none."""
    db = tmp_path / "s.db"
    with Store(db) as s:
        last = [_add(s, n, f"turn {n}") for n in (1, 2)][-1]
    old = sqlite3.connect(db, isolation_level=None)
    old.executescript(SCHEMA.replace(" AUTOINCREMENT", ""))
    old.execute("DELETE FROM turn WHERE id=?", (last,))
    new = old.execute(
        "INSERT INTO turn(session,seq,role,text,source,harness) VALUES ('s',3,'user','x','f','x')"
    ).lastrowid
    old.close()
    assert new == last + 1
    with Store(db) as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


@pytest.mark.parametrize("made_up", [2**63 - 1, 10**20], ids=["last-id", "too-big"])
def test_a_made_up_citation_does_not_use_up_the_ids(tmp_path: Path, made_up: int):
    db = tmp_path / "v3.db"
    _version_3_store(db, ["one"], cites=made_up)
    with Store(db) as s:
        assert _add(s, 2, "two") == 2


def test_an_upgrade_that_runs_out_of_space_says_so_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = tmp_path / "v3.db"
    _version_3_store(db, ["x" * 20_000])

    def no_room(self: Store, from_version: int) -> None:
        pages = self.conn.execute("PRAGMA page_count").fetchone()[0]
        self.conn.execute(f"PRAGMA max_page_count={pages}")

    with monkeypatch.context() as m:
        m.setattr(Store, "_safety_snapshot", no_room)
        with pytest.raises(sqlite3.OperationalError, match="full"):
            Store(db)
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert conn.execute("SELECT length(text) FROM turn").fetchall() == [(20_000,)]
    conn.close()


def test_an_upgrade_whose_write_the_system_refuses_reports_that_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Here SQLite rolls the transaction back by itself, unlike at ``max_page_count``, and a second
    ROLLBACK would hide the error behind "no transaction is active"."""
    resource = pytest.importorskip("resource", reason="POSIX-only")
    db = tmp_path / "v3.db"
    _version_3_store(db, ["x" * 20_000] * 300)  # past SQLite's page cache, so it writes early
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)

    def no_room(self: Store, from_version: int) -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (1_000_000, hard))

    with monkeypatch.context() as m:
        m.setattr(Store, "_safety_snapshot", no_room)
        try:
            with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                Store(db)
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert conn.execute("SELECT count(*), sum(length(text)) FROM turn").fetchone() == (
        300,
        6_000_000,
    )
    conn.close()


def test_a_failed_upgrade_leaves_version_3_and_the_next_open_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = tmp_path / "v3.db"
    _version_3_store(db, ["one"])

    def fail(self: Store, up_to: int) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as m:
        m.setattr(Store, "reserve_turn_ids", fail)  # after the table has been swapped
        with pytest.raises(sqlite3.OperationalError):
            Store(db)
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert conn.execute("SELECT text FROM turn").fetchall() == [("one",)]
    conn.close()
    with Store(db) as s:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert _add(s, 2, "two") == 2


def test_restore_rewinds_the_watermark_and_does_not_reissue_ids(tmp_path: Path):
    db = tmp_path / "s.db"
    with Store(db) as s:
        for n in (1, 2, 3):
            _add(s, n, f"turn {n}")
    _derived_to(db, 1)  # turns 2 and 3 are not derived yet when the snapshot is taken
    snap = bk.snapshot(db, tmp_path / "backups")
    with Store(db) as s:
        later = [_add(s, n, f"turn {n}") for n in (4, 5)]
    _derived_to(db, later[-1])  # their beliefs are in the store the restore throws away

    bk.restore(snap, db)

    assert _watermark(db) == 1
    with Store(db) as s:
        assert _add(s, 6, "after the restore") > later[-1]


@pytest.mark.parametrize(("cites", "expected"), [(2, 2), (None, 0)])
def test_restoring_a_snapshot_with_no_saved_watermark_reads_again_from_its_last_citation(
    tmp_path: Path, cites: int | None, expected: int
):
    old = tmp_path / "memware-20260101-000000.db"  # as an older memware wrote it: no state
    _version_3_store(old, ["one", "two", "three"], cites=cites)
    db = tmp_path / "s.db"
    with Store(db) as s:
        later = [_add(s, n, f"turn {n}") for n in range(1, 6)]
    _derived_to(db, later[-1])

    bk.restore(old, db)

    assert _watermark(db) == expected
    with Store(db) as s:
        assert _add(s, 6, "after the restore") > later[-1]


def test_after_a_wipe_the_watermark_comes_back_from_the_snapshot(tmp_path: Path):
    db = tmp_path / "s.db"
    with Store(db) as s:
        _add(s, 1, "one")
    _derived_to(db, 1)
    snap = bk.snapshot(db, tmp_path / "backups")
    db.unlink()
    md.state_path(db).unlink()

    bk.restore(snap, db)

    assert _watermark(db) == 1


def test_restoring_the_safety_copy_brings_its_watermark_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = tmp_path / "s.db"
    with Store(db) as s:
        for n in (1, 2, 3):
            _add(s, n, f"turn {n}")
    _derived_to(db, 1)
    snap = bk.snapshot(db, tmp_path / "backups")
    _derived_to(db, 3)
    clock = iter(datetime(2026, 1, 1, 0, 0, n, tzinfo=UTC) for n in range(10))
    monkeypatch.setattr(bk, "_now", lambda: next(clock))  # safety copies are named by the second

    previous = bk.restore(snap, db)
    assert _watermark(db) == 1
    bk.restore(previous, db)

    assert _watermark(db) == 3


@pytest.mark.parametrize("live", [1, 3], ids=["below", "above"])
def test_a_restore_that_fails_leaves_the_store_and_its_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: int
):
    db = tmp_path / "s.db"
    with Store(db) as s:
        for n in (1, 2, 3):
            _add(s, n, f"turn {n}")
    _derived_to(db, 2)
    snap = bk.snapshot(db, tmp_path / "backups")
    _derived_to(db, live)
    monkeypatch.setattr(bk, "RESTORE_WAIT_MS", 200)

    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            bk.restore(snap, db)
        writer.execute("ROLLBACK")

    assert _watermark(db) == live
    with Store(db) as s:
        assert s.stats()["turns"] == 3
    assert bk.restore(snap, db).exists()  # nothing is left held: the next one goes through


def test_a_crash_before_the_store_is_replaced_never_leaves_the_watermark_high(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A killed process puts nothing back. A low watermark reads turns again; a high one skips."""
    db = tmp_path / "s.db"
    with Store(db) as s:
        for n in (1, 2, 3):
            _add(s, n, f"turn {n}")
    _derived_to(db, 1)
    snap = bk.snapshot(db, tmp_path / "backups")
    _derived_to(db, 3)
    seen = []
    monkeypatch.setattr(bk, "_write_into", lambda snap, store: seen.append(_watermark(db)))
    bk.restore(snap, db)
    assert seen == [1]


def _restorable(tmp_path: Path, *, live: int, saved: int) -> tuple[Path, Path]:
    """A store with three turns and a snapshot of its first, with a watermark for each."""
    db = tmp_path / "s.db"
    with Store(db) as s:
        _add(s, 1, "one")
    _derived_to(db, saved)
    snap = bk.snapshot(db, tmp_path / "backups")
    with Store(db) as s:
        _add(s, 2, "two")
        _add(s, 3, "three")
    _derived_to(db, live)
    return db, snap


def test_ctrl_c_once_the_store_is_replaced_leaves_the_watermark_low(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Python raises it after the SQLite call that commits the copy, so the new store is there."""
    db, snap = _restorable(tmp_path, live=3, saved=1)
    copy = bk._write_into

    def interrupted(src: Path, dst: Path) -> None:
        copy(src, dst)
        raise KeyboardInterrupt

    monkeypatch.setattr(bk, "_write_into", interrupted)
    with pytest.raises(KeyboardInterrupt):
        bk.restore(snap, db)
    with Store(db) as s:
        assert _add(s, 2, "new evidence") > _watermark(db)


def test_a_higher_saved_watermark_waits_until_the_store_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db, snap = _restorable(tmp_path, live=1, saved=3)
    copy, seen = bk._write_into, []

    def look(src: Path, dst: Path) -> None:
        seen.append(_watermark(db))
        copy(src, dst)

    monkeypatch.setattr(bk, "_write_into", look)
    bk.restore(snap, db)
    assert seen == [1] and _watermark(db) == 3


def test_an_upgrade_that_fails_after_the_store_is_replaced_says_so_and_names_the_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    db, _ = _restorable(tmp_path, live=3, saved=1)
    old = tmp_path / "memware-20260101-000000.db"
    _version_3_store(old, ["from the older memware"])

    def full(self: Store) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as m:
        m.setattr(Store, "_stop_reusing_turn_ids", full)
        assert main(["--db", str(db), "restore", "--from", str(old)]) == 2
    err = capsys.readouterr().err
    (safety,) = tmp_path.glob("s.pre-restore-*.db")
    assert "disk is full" in err and safety.name in err and "as it was" not in err
    assert _watermark(db) == 0  # nothing in the snapshot is cited, so all of it is read again
    with Store(db) as s:  # the next open finishes the upgrade
        assert [r[0] for r in s.conn.execute("SELECT text FROM turn")] == ["from the older memware"]
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_a_restore_waits_for_no_derive_and_says_one_is_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """A derive that ends after the restore would write its own, higher watermark back."""
    db = tmp_path / "s.db"
    with Store(db) as s:
        _add(s, 1, "one")
    _derived_to(db, 1)
    snap = bk.snapshot(db, tmp_path / "backups")
    running = md.RunLock(md.state_path(db))
    assert running.acquire()
    try:
        assert main(["--db", str(db), "restore", "--from", str(snap)]) == 2
    finally:
        running.release()
    assert "a derive is running" in capsys.readouterr().err
    assert not list(tmp_path.glob("*.pre-restore-*"))
    assert main(["--db", str(db), "restore", "--from", str(snap)]) == 0


@pytest.mark.skipif(os.name != "posix", reason="symlinks need privileges on Windows")
def test_a_linked_store_keeps_its_watermark_beside_the_link(tmp_path: Path):
    real = tmp_path / "real" / "s.db"
    with Store(real) as s:
        for n in (1, 2, 3):
            _add(s, n, f"turn {n}")
    link = tmp_path / "s.db"
    link.symlink_to(real)
    _derived_to(link, 1)
    snap = bk.snapshot(link, tmp_path / "backups")
    _derived_to(link, 3)

    bk.restore(snap, link)

    assert _watermark(link) == 1
    assert not md.state_path(real).exists()


def test_each_safety_copy_has_its_own_watermark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = tmp_path / "s.db"
    with Store(db) as s:
        for n in (1, 2, 3):
            _add(s, n, f"turn {n}")
    _derived_to(db, 1)
    snap = bk.snapshot(db, tmp_path / "backups")
    now = bk._now()
    monkeypatch.setattr(bk, "_now", lambda: now)  # both restores in one second

    _derived_to(db, 2)
    first = bk.restore(snap, db)
    _derived_to(db, 3)
    second = bk.restore(snap, db)

    assert (_watermark(first), _watermark(second)) == (2, 3)


def test_a_damaged_store_keeps_its_log_and_its_watermark_in_the_safety_copy(tmp_path: Path):
    db = tmp_path / "s.db"
    with Store(db) as s:
        _add(s, 1, "one")
    snap = bk.snapshot(db, tmp_path / "backups")
    _derived_to(db, 7)
    db.write_bytes(b"not a database " * 100)
    Path(f"{db}-wal").write_bytes(b"old log")

    safety = bk.restore(snap, db)

    assert Path(f"{safety}-wal").read_bytes() == b"old log"
    assert (_watermark(safety), _watermark(db)) == (7, 0)
    with Store(db) as s:
        assert _add(s, 2, "after the restore") == 8


def test_nuke_removes_the_watermarks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MEMWARE_HOME", str(tmp_path / "home"))
    db = tmp_path / "s.db"
    with Store(db) as s:
        _add(s, 1, "one")
    _derived_to(db, 1)
    dest = tmp_path / "backups"
    snap = bk.snapshot(db, dest)
    main(["--db", str(db), "config", "backup.dest", str(dest)])
    assert main(["--db", str(db), "nuke", "--confirm", "DELETE ALL MEMWARE DATA"]) == 0
    assert not md.state_path(db).exists() and not md.state_path(snap).exists()


def test_retention_removes_the_watermark_with_its_snapshot(tmp_path: Path):
    old = tmp_path / "memware-20200101-000000.db"
    new = tmp_path / "memware-20200102-000000.db"
    for snap in (old, new):
        snap.write_bytes(b"x")
        md.state_path(snap).touch()

    assert bk.apply_retention(tmp_path, [1]) == [old]
    assert not md.state_path(old).exists() and md.state_path(new).exists()
