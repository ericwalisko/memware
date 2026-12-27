"""Restore is the recovery path, so it must not lose what it replaces: the safety copy holds every
committed row, including those still only in the write-ahead log, and a restore that cannot finish
leaves the store as it was."""

import errno
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from memware import backup as bk
from memware.cli import main
from memware.residue import check_file
from memware.store import Store

MARKER = "committed after the snapshot, still only in the write-ahead log"


def _add_turn(conn: sqlite3.Connection, seq: int, text: str) -> None:
    conn.execute(
        "INSERT INTO turn(session,seq,ts,role,text,source,harness) "
        "VALUES ('s',?,'t','assistant',?,'x','claude-code')",
        (seq, text),
    )


def _texts(db: Path) -> list[str]:
    with closing(sqlite3.connect(db)) as c:
        return [r[0] for r in c.execute("SELECT text FROM turn ORDER BY seq")]


def _store_and_snapshot(tmp_path: Path) -> tuple[Path, Path]:
    db = tmp_path / "m.db"
    with Store(db) as s:
        _add_turn(s.conn, 0, "in the snapshot")
    return db, bk.snapshot(db, tmp_path / "backups")


def test_the_safety_copy_holds_commits_that_are_only_in_the_wal(tmp_path):
    db, snap = _store_and_snapshot(tmp_path)
    with closing(sqlite3.connect(db, isolation_level=None)) as client:
        client.execute("PRAGMA wal_autocheckpoint=0")
        _add_turn(client, 1, MARKER)
        assert Path(f"{db}-wal").stat().st_size > 0

        safety = bk.restore(snap, db)

        assert _texts(safety) == ["in the snapshot", MARKER]
        assert not Path(f"{safety}-wal").exists()  # SQLite would read it into the copy
        # the client that stayed open reads the restored store, not the one it had
        assert [r[0] for r in client.execute("SELECT text FROM turn")] == ["in the snapshot"]
    assert _texts(db) == ["in the snapshot"]


@pytest.mark.parametrize("content", [b"", b"not a database " * 100], ids=["empty", "garbage"])
def test_a_snapshot_that_is_not_a_database_leaves_the_store_alone(tmp_path, content):
    db, _ = _store_and_snapshot(tmp_path)
    bad = tmp_path / "memware-20260101-000000.db"
    bad.write_bytes(content)
    with pytest.raises(ValueError, match="not a usable snapshot"):
        bk.restore(bad, db)
    assert _texts(db) == ["in the snapshot"]
    assert not list(tmp_path.glob("*.pre-restore-*"))


def test_restore_gives_up_on_a_locked_store_and_leaves_it_alone(tmp_path, monkeypatch):
    db, snap = _store_and_snapshot(tmp_path)
    monkeypatch.setattr(bk, "RESTORE_WAIT_MS", 300, raising=False)
    with closing(sqlite3.connect(db, isolation_level=None)) as writer:
        _add_turn(writer, 1, MARKER)
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            bk.restore(snap, db)
        writer.execute("ROLLBACK")
    assert _texts(db) == ["in the snapshot", MARKER]


def test_a_damaged_store_is_set_aside_byte_for_byte_and_replaced(tmp_path):
    db, snap = _store_and_snapshot(tmp_path)
    damaged = b"not a database " * 100
    db.write_bytes(damaged)
    Path(f"{db}-wal").write_bytes(b"old log")

    safety = bk.restore(snap, db)

    assert safety.read_bytes() == damaged
    assert Path(f"{safety}-wal").read_bytes() == b"old log"
    assert _texts(db) == ["in the snapshot"]


@pytest.mark.skipif(os.name != "posix", reason="symlinks need privileges on Windows")
def test_a_damaged_store_behind_a_link_keeps_its_log_and_the_link(tmp_path):
    db, snap = _store_and_snapshot(tmp_path)
    link = tmp_path / "link.db"
    link.symlink_to(db)
    damaged = b"not a database " * 100
    db.write_bytes(damaged)
    Path(f"{db}-wal").write_bytes(b"old log")

    safety = bk.restore(snap, link)

    assert safety.read_bytes() == damaged
    assert Path(f"{safety}-wal").read_bytes() == b"old log"
    assert link.is_symlink()
    assert _texts(db) == ["in the snapshot"]


@pytest.mark.parametrize("keep", [0.5, 0.05], ids=["half", "stub"])
def test_a_store_cut_short_is_set_aside_and_replaced(tmp_path, keep):
    db, snap = _store_and_snapshot(tmp_path)
    whole = db.read_bytes()
    cut = whole[: int(len(whole) * keep)]
    db.write_bytes(cut)

    safety = bk.restore(snap, db)

    assert safety.read_bytes() == cut
    assert _texts(db) == ["in the snapshot"]


def test_a_failure_while_replacing_a_damaged_store_leaves_its_files(tmp_path, monkeypatch):
    db, snap = _store_and_snapshot(tmp_path)
    damaged = b"not a database " * 100
    db.write_bytes(damaged)
    Path(f"{db}-wal").write_bytes(b"old log")

    def full(snap, store):
        assert store != db  # the new file is built beside it
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(bk, "_write_into", full)
    with pytest.raises(OSError, match="No space"):
        bk.restore(snap, db)

    assert db.read_bytes() == damaged and Path(f"{db}-wal").read_bytes() == b"old log"
    assert not list(tmp_path.glob("*.mw-tmp*"))


@pytest.mark.parametrize("full_at", ["m.db", "m.db-wal"])
def test_a_safety_copy_that_fails_stops_the_restore_and_leaves_no_half_copy(
    tmp_path, monkeypatch, full_at
):
    """SQLite deletes the log of a store it cannot read when it closes it, so with no safety copy
    made the log has to be put back."""
    db, snap = _store_and_snapshot(tmp_path)
    damaged = b"not a database " * 100
    db.write_bytes(damaged)
    Path(f"{db}-wal").write_bytes(b"old log")
    copy = bk.shutil.copyfile

    def full(src, dst):
        if Path(src).name == full_at:
            raise OSError(errno.ENOSPC, "No space left on device")
        return copy(src, dst)

    monkeypatch.setattr(bk.shutil, "copyfile", full)
    with pytest.raises(OSError, match="No space"):
        bk.restore(snap, db)

    assert db.read_bytes() == damaged and Path(f"{db}-wal").read_bytes() == b"old log"
    assert not list(tmp_path.glob("*.pre-restore-*"))


def _one_damaged_page(tmp_path):
    """A store with one unreadable page of turns, a snapshot from before, and a client that holds it
    open with a committed row only in the log."""
    db = tmp_path / "m.db"
    with Store(db) as s:
        for n in range(200):
            _add_turn(s.conn, n, f"row {n:04} " + "x" * 200)
    snap = bk.snapshot(db, tmp_path / "backups")
    raw = bytearray(db.read_bytes())
    page = raw.index(b"row 0100 ") // 4096 * 4096
    raw[page : page + 4096] = b"\xff" * 4096
    db.write_bytes(raw)
    client = sqlite3.connect(db, isolation_level=None)
    client.execute("PRAGMA wal_autocheckpoint=0")
    _add_turn(client, 1000, MARKER)
    return db, snap, client


def _last(db):
    with closing(sqlite3.connect(db)) as c:
        return c.execute("SELECT text FROM turn WHERE id=201").fetchone()


@pytest.mark.parametrize("client_open", [True, False], ids=["client", "no-client"])
def test_a_partly_damaged_store_keeps_the_commits_in_its_log(tmp_path, client_open):
    db, snap, client = _one_damaged_page(tmp_path)
    if not client_open:  # as a killed client leaves it: the log is there and nothing has it open
        dead = tmp_path / "dead" / "m.db"
        dead.parent.mkdir()
        for suffix in ("", "-wal"):
            dead.with_name(f"m.db{suffix}").write_bytes(Path(f"{db}{suffix}").read_bytes())
        client.close()
        db = dead

    if client_open and sys.platform == "win32":  # which deletes no file that is open
        before = db.read_bytes()
        with pytest.raises(PermissionError, match="close Claude Code"):
            bk.restore(snap, db)
        assert db.read_bytes() == before and Path(f"{db}-wal").stat().st_size
        (safety,) = tmp_path.glob("m.pre-restore-*.db")
    else:
        safety = bk.restore(snap, db)
        assert len(_texts(db)) == 200

    client.close()
    assert _last(safety) == (MARKER,)


@pytest.mark.parametrize("content", [b"", b"not a database " * 100], ids=["emptied", "garbage"])
def test_a_set_aside_log_outlives_the_restore_and_later_looks_at_the_copy(tmp_path, content):
    db, snap = _store_and_snapshot(tmp_path)
    db.write_bytes(content)
    Path(f"{db}-wal").write_bytes(b"old log")
    safety = bk.restore(snap, db)
    assert _texts(db) == ["in the snapshot"]

    with pytest.raises(bk.InvalidSnapshot):
        bk.restore(safety, db)
    assert check_file(safety, "old log").wal_occurrences == 1
    assert Path(f"{safety}-wal").read_bytes() == b"old log"


def test_a_store_locked_for_reading_too_is_not_taken_for_a_damaged_one(tmp_path, monkeypatch):
    db, snap = _store_and_snapshot(tmp_path)
    monkeypatch.setattr(bk, "RESTORE_WAIT_MS", 300)
    with closing(sqlite3.connect(db, isolation_level=None)) as client:
        client.execute("PRAGMA locking_mode=EXCLUSIVE")
        _add_turn(client, 1, MARKER)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            bk.restore(snap, db)
    assert _texts(db) == ["in the snapshot", MARKER]
    assert not list(tmp_path.glob("*.pre-restore-*"))


def test_a_store_with_a_damaged_search_index_can_be_restored_over_and_back(tmp_path):
    db, snap = _store_and_snapshot(tmp_path)
    with Store(db) as s:
        s.conn.execute(
            "INSERT INTO passage(turn_id,ord,start_char,end_char,text) VALUES (1,0,0,5,'later')"
        )
        s.conn.execute("UPDATE passage_fts_data SET block=zeroblob(length(block)) WHERE id > 10")
    safety = bk.restore(snap, db)
    bk.restore(safety, db)
    with Store(db) as s:
        assert [r[0] for r in s.conn.execute("SELECT text FROM passage")] == ["later"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_a_log_put_back_beside_the_store_is_private(tmp_path, monkeypatch):
    db, snap = _store_and_snapshot(tmp_path)
    db.write_bytes(b"not a database " * 100)
    Path(f"{db}-wal").write_bytes(b"old log")

    def full(snap, store):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(bk, "_put_in_place", full)
    with pytest.raises(OSError, match="No space"):
        bk.restore(snap, db)
    assert Path(f"{db}-wal").read_bytes() == b"old log"
    assert Path(f"{db}-wal").stat().st_mode & 0o077 == 0


def test_a_store_missing_only_its_last_free_page_is_restored_over(tmp_path):
    """SQLite vacuums such a file into a whole copy, and refuses to open it for writing."""
    db, snap = _store_and_snapshot(tmp_path)
    with Store(db) as s:
        for n in range(1, 200):
            _add_turn(s.conn, n, f"row {n:04} " + "x" * 200)
        s.conn.execute("DELETE FROM turn WHERE seq > 0")
    os.truncate(db, db.stat().st_size - 4096)
    safety = bk.restore(snap, db)
    assert _texts(safety) == ["in the snapshot"] and _texts(db) == ["in the snapshot"]


def test_a_log_that_cannot_go_back_stays_beside_the_copy(tmp_path, monkeypatch):
    db, snap = _store_and_snapshot(tmp_path)
    db.write_bytes(b"not a database " * 100)
    Path(f"{db}-wal").write_bytes(b"old log")
    copy = bk.shutil.copyfile

    def full(src, dst):
        if Path(src).name == "m.db":
            raise OSError(errno.ENOSPC, "No space left on device")
        return copy(src, dst)

    def refuse(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(bk.shutil, "copyfile", full)
    monkeypatch.setattr(bk.shutil, "move", refuse)
    with pytest.raises(OSError, match="No space"):
        bk.restore(snap, db)
    (log,) = tmp_path.glob("m.pre-restore-*.db-wal")
    assert log.read_bytes() == b"old log"


def test_a_full_disk_while_copying_a_partly_damaged_store_is_what_gets_reported(
    tmp_path, monkeypatch, capsys
):
    db, snap, client = _one_damaged_page(tmp_path)
    dead = tmp_path / "dead" / "m.db"
    dead.parent.mkdir()
    for suffix in ("", "-wal"):
        dead.with_name(f"m.db{suffix}").write_bytes(Path(f"{db}{suffix}").read_bytes())
    client.close()
    copy = bk.shutil.copyfile

    def full(src, dst):
        if Path(src).name == "m.db":
            raise OSError(errno.ENOSPC, "No space left on device")
        return copy(src, dst)

    monkeypatch.setattr(bk.shutil, "copyfile", full)
    assert main(["--db", str(dead), "restore", "--from", str(snap)]) == 2
    assert "No space left" in capsys.readouterr().err
    assert not [p for p in dead.parent.iterdir() if "pre-restore" in p.name]
    assert _last(dead) == (MARKER,)


def test_what_a_killed_restore_left_is_cleared_after_a_day_and_by_nuke(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMWARE_HOME", str(tmp_path / "home"))
    db, snap = _store_and_snapshot(tmp_path)
    old = tmp_path / ".m.db.ab12.mw-tmp"
    recent = tmp_path / ".m.pre-restore-20260101-000000.db.cd34.mw-tmp"
    for f in (old, recent):
        f.write_bytes(b"transcript text")
    os.utime(old, (0, 0))
    bk.restore(snap, db)
    assert not old.exists() and recent.exists()
    assert main(["--db", str(db), "nuke", "--confirm", "DELETE ALL MEMWARE DATA"]) == 0
    assert not recent.exists()


def test_a_locked_store_makes_the_restore_command_exit_2(tmp_path, monkeypatch, capsys):
    db, snap = _store_and_snapshot(tmp_path)
    monkeypatch.setattr(bk, "RESTORE_WAIT_MS", 300)
    with closing(sqlite3.connect(db, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert main(["--db", str(db), "restore", "--from", str(snap)]) == 2
        writer.execute("ROLLBACK")
    assert "the store is as it was" in capsys.readouterr().err
    assert _texts(db) == ["in the snapshot"]


def test_a_log_left_by_a_deleted_store_does_not_reach_the_restored_one(tmp_path):
    db, snap = _store_and_snapshot(tmp_path)
    wal = Path(f"{db}-wal")
    with closing(sqlite3.connect(db, isolation_level=None)) as client:
        client.execute("PRAGMA wal_autocheckpoint=0")
        _add_turn(client, 1, MARKER)
        left_behind = wal.read_bytes()
    db.unlink()
    wal.write_bytes(left_behind)

    bk.restore(snap, db)

    assert _texts(db) == ["in the snapshot"]


def test_a_second_restore_in_the_same_second_keeps_the_first_safety_copy(tmp_path, monkeypatch):
    db, snap = _store_and_snapshot(tmp_path)
    frozen = bk._now()
    monkeypatch.setattr(bk, "_now", lambda: frozen)
    with Store(db) as s:
        _add_turn(s.conn, 1, MARKER)

    first = bk.restore(snap, db)
    second = bk.restore(snap, db)

    assert first != second
    assert _texts(first) == ["in the snapshot", MARKER]
    assert _texts(second) == ["in the snapshot"]


def test_the_restore_command_reports_a_bad_snapshot_and_exits_2(tmp_path, capsys):
    db, _ = _store_and_snapshot(tmp_path)
    bad = tmp_path / "memware-20260101-000000.db"
    bad.write_bytes(b"")
    assert main(["--db", str(db), "restore", "--from", str(bad)]) == 2
    assert "nothing changed" in capsys.readouterr().err


def test_a_snapshot_with_another_page_size_still_restores(tmp_path):
    db, snap = _store_and_snapshot(tmp_path)
    with closing(sqlite3.connect(snap, isolation_level=None)) as c:
        c.execute("PRAGMA journal_mode=DELETE")
        c.execute("PRAGMA page_size=1024")
        c.execute("VACUUM")
        assert c.execute("PRAGMA page_size").fetchone()[0] == 1024
    with Store(db) as s:
        _add_turn(s.conn, 1, MARKER)

    safety = bk.restore(snap, db)

    assert _texts(safety) == ["in the snapshot", MARKER]
    assert _texts(db) == ["in the snapshot"]
