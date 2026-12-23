"""A turn id is never used twice: the derive watermark and every ``/turn/<id>`` pointer rely
on it."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from memware import backup as bk
from memware import derive as md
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


def test_a_restore_that_fails_to_copy_leaves_the_store_and_does_not_raise_the_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = tmp_path / "s.db"
    with Store(db) as s:
        for n in (1, 2, 3):
            _add(s, n, f"turn {n}")
    _derived_to(db, 3)
    snap = bk.snapshot(db, tmp_path / "backups")
    _derived_to(db, 1)  # below the snapshot's
    copy = bk.shutil.copy2

    def fail_on_the_snapshot(src: Path, dst: Path) -> None:
        if src == snap:
            raise OSError("disk full")
        copy(src, dst)

    monkeypatch.setattr(bk.shutil, "copy2", fail_on_the_snapshot)
    with pytest.raises(OSError, match="disk full"):
        bk.restore(snap, db)

    assert _watermark(db) == 1
    with Store(db) as s:
        assert s.stats()["turns"] == 3


def test_retention_removes_the_watermark_with_its_snapshot(tmp_path: Path):
    old = tmp_path / "memware-20200101-000000.db"
    new = tmp_path / "memware-20200102-000000.db"
    for snap in (old, new):
        snap.touch()
        md.state_path(snap).touch()

    assert bk.apply_retention(tmp_path, [1]) == [old]
    assert not md.state_path(old).exists() and md.state_path(new).exists()
