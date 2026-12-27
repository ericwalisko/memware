"""SQLite schema and connection handling."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from memware.fsperm import PRIVATE_DIR, create_private, private_dir, tighten, tighten_store
from memware.residue import FTS_TABLES, deleted_terms

# AUTOINCREMENT, so a deleted turn's id is never issued again: the derive watermark and every
# memware:session/<id>/turn/<n> pointer take an id to name one turn for good.
_TURN_TABLE = """CREATE TABLE IF NOT EXISTS turn (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  session   TEXT NOT NULL,
  seq       INTEGER NOT NULL,
  ts        TEXT,
  role      TEXT NOT NULL,
  text      TEXT NOT NULL,
  source    TEXT NOT NULL,
  harness   TEXT NOT NULL,
  use_count INTEGER NOT NULL DEFAULT 0,
  last_used TEXT,
  -- What started the session, as the harness recorded it: Claude Code writes "cli" for an
  -- interactive session and "sdk-cli" for `claude -p`. NULL when the parser cannot know.
  entrypoint TEXT,
  UNIQUE(source, seq)
)"""
_TURN_INDEX = "CREATE INDEX IF NOT EXISTS turn_session_idx ON turn(session, seq)"
_TURN_TRIGGER = """CREATE TRIGGER IF NOT EXISTS turn_ad_passages AFTER DELETE ON turn BEGIN
  DELETE FROM passage WHERE turn_id = old.id;
END"""
_TURN_COLUMNS = (
    "id, session, seq, ts, role, text, source, harness, use_count, last_used, entrypoint"
)

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS belief (
  id            INTEGER PRIMARY KEY,
  key           TEXT NOT NULL,
  subject       TEXT NOT NULL,
  relation      TEXT NOT NULL,
  value         TEXT NOT NULL,
  valid_from    TEXT NOT NULL,
  valid_to      TEXT,
  recorded_at   TEXT NOT NULL,
  superseded_by INTEGER,
  status        TEXT NOT NULL DEFAULT 'committed',
  reliability   REAL NOT NULL DEFAULT 0.5,
  source        TEXT,
  use_count     INTEGER NOT NULL DEFAULT 0,
  last_used     TEXT
);
CREATE INDEX IF NOT EXISTS belief_key_idx ON belief(key, valid_from);
CREATE VIRTUAL TABLE IF NOT EXISTS belief_fts USING fts5(
  subject, relation, value, content='belief', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS belief_ai AFTER INSERT ON belief BEGIN
  INSERT INTO belief_fts(rowid, subject, relation, value)
  VALUES (new.id, new.subject, new.relation, new.value);
END;
CREATE TRIGGER IF NOT EXISTS belief_ad AFTER DELETE ON belief BEGIN
  INSERT INTO belief_fts(belief_fts, rowid, subject, relation, value)
  VALUES ('delete', old.id, old.subject, old.relation, old.value);
END;
CREATE TRIGGER IF NOT EXISTS belief_au AFTER UPDATE OF subject, relation, value ON belief BEGIN
  INSERT INTO belief_fts(belief_fts, rowid, subject, relation, value)
  VALUES ('delete', old.id, old.subject, old.relation, old.value);
  INSERT INTO belief_fts(rowid, subject, relation, value)
  VALUES (new.id, new.subject, new.relation, new.value);
END;

{_TURN_TABLE};
{_TURN_INDEX};

-- Turns are ranked through their passages (see memware.passage): a ~400-token
-- span of one turn, anchored by turn_id and start_char. Only passages are
-- indexed; the turn text stays whole for reading a session back.
CREATE TABLE IF NOT EXISTS passage (
  id         INTEGER PRIMARY KEY,
  turn_id    INTEGER NOT NULL,
  ord        INTEGER NOT NULL,
  start_char INTEGER NOT NULL,
  end_char   INTEGER NOT NULL,
  text       TEXT NOT NULL,
  UNIQUE(turn_id, ord)
);
CREATE VIRTUAL TABLE IF NOT EXISTS passage_fts USING fts5(
  text, content='passage', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS passage_ai AFTER INSERT ON passage BEGIN
  INSERT INTO passage_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS passage_ad AFTER DELETE ON passage BEGIN
  INSERT INTO passage_fts(passage_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
{_TURN_TRIGGER};

CREATE TABLE IF NOT EXISTS cursor (
  source     TEXT PRIMARY KEY,
  offset     INTEGER NOT NULL,
  seq        INTEGER NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review (
  id           INTEGER PRIMARY KEY,
  belief_id    INTEGER NOT NULL,
  incumbent_id INTEGER,
  reason       TEXT NOT NULL,
  opened_at    TEXT NOT NULL,
  decided_at   TEXT,
  decision     TEXT,
  external_ref TEXT
);

-- Why and when a belief was retracted (memware.ledger.retract). A table beside ``belief``
-- rather than columns on it, so an existing store gains it on open with no migration and
-- ``INSERT INTO belief SELECT *`` from an older store (memware.eval) still lines up.
CREATE TABLE IF NOT EXISTS retraction (
  belief_id    INTEGER PRIMARY KEY,
  retracted_at TEXT NOT NULL,
  reason       TEXT NOT NULL
);

-- A person confirmed a belief derive wrote: asserted the same value again (``memware assert``,
-- ``remember``) or approved it in review. The belief row keeps its session source; this row is
-- what makes it human-stated to the injection gate (memware.volatile). Beside ``belief`` for
-- the same reason as ``retraction``.
CREATE TABLE IF NOT EXISTS confirmation (
  belief_id    INTEGER PRIMARY KEY,
  confirmed_at TEXT NOT NULL,
  source       TEXT
);

-- One-time notices ``memware notice`` has given for this store, by key. In the store, not the
-- memware home: once per store, and a home that will not parse or take a write cannot repeat one.
CREATE TABLE IF NOT EXISTS notice (
  key      TEXT PRIMARY KEY,
  shown_at TEXT NOT NULL,
  version  TEXT NOT NULL
);
"""


def _default_db_path() -> Path:
    """The store path: ``$MEMWARE_DB`` if set, else ``memware.db`` under the memware home
    (which is XDG-aware for fresh installs; see :func:`memware.config.memware_home`)."""
    env = os.environ.get("MEMWARE_DB")
    if env:
        return Path(env).expanduser()
    from memware.config import memware_home

    return memware_home() / "memware.db"


DEFAULT_DB = _default_db_path()

SCHEMA_VERSION = 4
"""Bumped when an existing file needs work beyond ``CREATE ... IF NOT EXISTS``.

1. Passages replace whole-turn FTS: ``turn_fts`` is dropped and every existing
   turn is chunked into the ``passage`` table on first open.
2. Sweep harness-injected user boilerplate (:data:`BOILERPLATE_PREFIXES`) that
   older parsers indexed — a skill's ``Base directory for this skill:`` preamble
   recurs in every session that loaded the skill and crowds recall. New parsers
   never index it; this one-time sweep cleans stores written before the fix, so
   nobody has to run ``memware prune`` by hand.
3. ``turn.entrypoint`` records what started a session, so ``memware derive`` can read
   interactive sessions only. The column is added, and the Claude Code turns already indexed
   take the entrypoint their transcript records, if the transcript is still on disk
   (:meth:`Store.backfill_entrypoints`). No row is removed.
4. ``turn`` is rebuilt with ``AUTOINCREMENT``, keeping every row and id, so the id of a deleted
   turn is never issued again. The sequence starts past every id the store is known to have
   issued: the highest one left, the highest a belief cites and the derive watermark.
"""

BOILERPLATE_PREFIXES: tuple[str, ...] = (
    "Base directory for this skill:",  # re-injected every session a skill loads in
    "Caveat: The messages below were generated by the user while running local commands",
)
"""User-role text that the harness injects, not something a person wrote. The Claude Code
parser skips these at ingest; the version-2 migration deletes any already indexed."""


def project_dir(source: str) -> str:
    """The directory a transcript's session belongs to: the transcript's own directory, or for a
    Claude Code subagent transcript (``<project>/<session>/subagents/<agent>.jsonl``) the
    project directory above it."""
    parent = Path(source).parent
    if parent.name == "subagents":
        parent = parent.parent.parent
    return str(parent)


def now_iso() -> str:
    """Current UTC time as ISO-8601 with second precision."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def age_hours(ts: str | None, now: datetime | None = None) -> float | None:
    """Hours from an ISO-8601 timestamp (naive means UTC) to ``now``; None when absent or
    unparseable. UTC arithmetic throughout, so the local zone and daylight time never enter."""
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - t).total_seconds() / 3600.0


BUSY_TIMEOUT_MS = 60_000
"""How long a connection waits for another's write lock before failing with "database is locked",
unless its caller chose otherwise. This is for writes that must land: a sync, a belief, a prune. A
scrub holds the lock for seconds at a time on a large store (VACUUM took 2.4 s at 150,000 turns),
and so does a prune's own delete; a hook's sync or a Hermes belief write that arrives then waits
it out rather than fail and lose the write."""

SHORT_WAIT_MS = 250
"""The wait for a write nothing depends on, such as a use count (:meth:`Store.try_write`), and for
a connection opened on a foreground path that only reads. Recall runs before an agent's turn, and
a use count is not worth stalling it behind a sync or a scrub."""

HOOK_SYNC_WAIT_MS = 5_000
"""The wait of a ``memware sync --from-hook``. Claude Code gives the foreground PreCompact sync 30
seconds; waiting well under that, and giving up quietly, loses nothing, because the next sync
catches up from each transcript's cursor."""

CHECKPOINT_WAIT_MS = 10_000
"""How long a scrub keeps trying to empty the write-ahead log while readers hold it. It never
waits inside SQLite, where a ``TRUNCATE`` checkpoint would hold the write lock the whole time."""


@dataclass(frozen=True)
class Scrubbed:
    """What :meth:`Store.scrub` did."""

    indexes: tuple[str, ...]
    """The FTS tables merged."""
    rebuilt: tuple[str, ...]
    """Those a merge left holding terms of deleted rows, which were then rebuilt."""
    wal_truncated: bool
    """False when a reader kept the write-ahead log from being emptied."""
    seconds: float


class Store:
    """One SQLite database holding turns, beliefs, cursors and reviews.

    The connection is opened in WAL mode so readers never block on writers;
    every writer keeps its transaction short.
    """

    def __init__(
        self, path: str | os.PathLike[str] | None = None, *, busy_timeout_ms: int | None = None
    ) -> None:
        """``busy_timeout_ms`` is how long this connection waits for another's write lock:
        :data:`BUSY_TIMEOUT_MS` by default, for writes that must land, and :data:`SHORT_WAIT_MS`
        for a foreground path that only reads and records uses."""
        self.path = Path(path).expanduser() if path else DEFAULT_DB
        self.busy_timeout_ms = BUSY_TIMEOUT_MS if busy_timeout_ms is None else busy_timeout_ms
        on_disk = str(self.path) != ":memory:"
        if on_disk:
            private_dir(self.path.parent)
            with contextlib.suppress(OSError):  # SQLite says why a store cannot be created
                create_private(self.path)  # 0600 before SQLite creates it 0644 (memware.fsperm)
        self.conn = sqlite3.connect(str(self.path), isolation_level=None)
        try:
            self._open()
        except BaseException:
            self.conn.close()  # a store that could not open, say locked mid-upgrade, holds nothing
            raise
        if on_disk:
            self._make_private()

    def _make_private(self) -> None:
        """Tighten a store an older memware created under the default umask: the file and its
        ``-wal``/``-shm`` to 0600, and the memware home, when the store is in it, to 0700. A directory
        ``MEMWARE_DB`` names elsewhere is not memware's to change."""
        from memware.config import memware_home

        tighten_store(self.path)
        home = memware_home()
        if self.path.parent.resolve() == home.resolve():
            tighten(home, PRIVATE_DIR)

    def _open(self) -> None:
        """Set the connection up and bring the schema current. On a current store this takes no
        write lock. The first open after an upgrade that adds a table does, and waits for it as
        long as this connection waits: a short-wait open raises "database is locked" instead of
        stalling, and the next open creates the table."""
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # WAL allows one writer at a time; wait-and-retry rather than failing a concurrent
        # write with "database is locked". Several memware processes can touch the store at
        # once — the SessionStart catch-up, a session-end sync, the backup cron, and a prune.
        self.conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        # Overwrite deleted content with zeros instead of only unlinking it, so a removed turn
        # leaves no readable copy on a free page. SQLite builds disagree on the default
        # (Anaconda's Python turns it on, Homebrew's leaves it off), so it is set, not assumed.
        self.conn.execute("PRAGMA secure_delete=ON")
        if not self._has_fts5():
            raise RuntimeError("this SQLite build lacks FTS5; memware requires it")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Bring an older file up to :data:`SCHEMA_VERSION`. Runs once, in one transaction.

        A store written before version 1 indexed whole turns in ``turn_fts``. That
        table and its triggers go, and every turn already on disk is chunked — a
        few seconds for a 30-day corpus, and only on the first open after upgrade.
        """
        version = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        if version >= SCHEMA_VERSION:
            return
        self._safety_snapshot(version)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if version < 1:
                self.conn.execute("DROP TRIGGER IF EXISTS turn_ai")
                self.conn.execute("DROP TRIGGER IF EXISTS turn_ad")
                self.conn.execute("DROP TABLE IF EXISTS turn_fts")
                self.backfill_passages()
            if version < 2:
                for prefix in BOILERPLATE_PREFIXES:
                    self.conn.execute(
                        "DELETE FROM turn WHERE role='user' AND text LIKE ?", (prefix + "%",)
                    )
            if version < 3:
                columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(turn)")}
                if "entrypoint" not in columns:  # a store created at version 3 already has it
                    self.conn.execute("ALTER TABLE turn ADD COLUMN entrypoint TEXT")
                self.backfill_entrypoints()
            if version < 4:
                self._stop_reusing_turn_ids()
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except BaseException:
            if self.conn.in_transaction:  # SQLite has rolled back by itself on some full disks
                self.conn.execute("ROLLBACK")
            raise
        finally:
            if self.conn.in_transaction:
                self.conn.execute("COMMIT")

    def _stop_reusing_turn_ids(self) -> None:
        """Version 4, inside :meth:`_migrate`'s transaction. SQLite cannot add ``AUTOINCREMENT``
        to a table, so ``turn`` is copied into a new one; its index and trigger go with the old
        table and are made again. A table that already has it, in a new store or one another
        process just upgraded, is not copied."""
        from memware.ledger import highest_cited_turn

        table = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='turn'"
        ).fetchone()[0]
        if "AUTOINCREMENT" not in table:
            new = _TURN_TABLE.replace("IF NOT EXISTS turn (", "turn_new (")
            self.conn.execute(new)
            self.conn.execute(
                f"INSERT INTO turn_new({_TURN_COLUMNS}) SELECT {_TURN_COLUMNS} FROM turn"
            )
            self.conn.execute("DROP TABLE turn")  # fires no delete trigger: passages stay
            self.conn.execute("ALTER TABLE turn_new RENAME TO turn")
            self.conn.execute(_TURN_INDEX)
            self.conn.execute(_TURN_TRIGGER)
        watermark = None
        if str(self.path) != ":memory:":
            from memware.derive import state_path, stored_watermark

            watermark = stored_watermark(state_path(self.path))
        self.reserve_turn_ids(max(highest_cited_turn(self.conn), watermark or 0))

    def reserve_turn_ids(self, up_to: int) -> None:
        """Never issue a turn id at or below ``up_to``. The sequence only moves forward."""
        raised = self.conn.execute(
            "UPDATE sqlite_sequence SET seq=max(seq, ?) WHERE name='turn'", (up_to,)
        )
        if not raised.rowcount:  # no turn was ever inserted
            self.conn.execute("INSERT INTO sqlite_sequence(name, seq) VALUES ('turn', ?)", (up_to,))

    def _safety_snapshot(self, from_version: int) -> None:
        """Before a schema migration alters an existing store, snapshot it to the configured
        backup destination if there is one — so a memware update that changes *what is
        stored* is always reversible. Best-effort: never blocks the open."""
        if from_version <= 0 or str(self.path) == ":memory:":
            return  # brand-new store: nothing to protect
        try:
            from memware import backup as bk
            from memware.config import get_dotted, load_config

            dest = get_dotted(load_config(), "backup.dest")
            if not dest:
                return
            self.conn.commit()
            bk.snapshot(self.path, dest)
        except Exception:
            pass  # a failed safety copy must not stop the upgrade

    def backfill_passages(self, *, batch: int = 1000) -> int:
        """Chunk every turn that has no passages yet. Returns the number of turns done."""
        from memware.passage import index_turn

        done, after = 0, -1
        while True:
            rows = self.conn.execute(
                "SELECT t.id, t.text FROM turn t LEFT JOIN passage p ON p.turn_id = t.id "
                "WHERE t.id > ? AND p.id IS NULL ORDER BY t.id LIMIT ?",
                (after, batch),
            ).fetchall()
            if not rows:
                return done
            for r in rows:
                index_turn(self.conn, int(r["id"]), r["text"])
            after = int(rows[-1]["id"])
            done += len(rows)

    def backfill_entrypoints(self) -> int:
        """Set ``entrypoint`` on Claude Code turns indexed before the column existed, from the
        first conversation record of their transcript. Returns the number of turns set.

        One read per source, stopping at that record: about a second for two thousand transcripts
        on a laptop, once, on the first open after the upgrade. A transcript that is gone, or that predates Claude Code
        recording the field, leaves its turns NULL, which derive reads as interactive."""
        from memware.ingest.claude_code import transcript_entrypoint

        sources = [
            r[0]
            for r in self.conn.execute(
                "SELECT DISTINCT source FROM turn WHERE harness='claude-code' AND entrypoint IS NULL"
            )
        ]
        done = 0
        for source in sources:
            entrypoint = transcript_entrypoint(Path(source))
            if entrypoint:
                done += self.conn.execute(
                    "UPDATE turn SET entrypoint=? WHERE source=? AND entrypoint IS NULL",
                    (entrypoint, source),
                ).rowcount
        return done

    def scrub(self, progress: Callable[[str], None] | None = None) -> Scrubbed:
        """Rewrite the file so the text of deleted rows leaves it, after a delete has committed.

        ``secure_delete`` zeroes what a delete frees, but not what an FTS5 index keeps: its
        ``'delete'`` adds a tombstone and leaves the term on its page until a merge. So each index is
        merged into one segment (``'optimize'``, which drops the tombstones), checked for any term
        no live row holds, and rebuilt from its content table if one is left. ``VACUUM`` then
        rewrites the file without its free pages, and the write-ahead log, whose frames hold
        earlier copies of pages, is emptied (:meth:`_empty_log`).

        Each step is its own transaction, so a writer waits for one step (at most seconds), not
        for the whole scrub, and emptying the log holds no lock while it waits for readers;
        ``wal_truncated`` is False when one was still reading after :data:`CHECKPOINT_WAIT_MS`.
        At 150,000 turns (565 MB) the merge takes 0.9 s and VACUUM 2.4 s. ``progress`` hears each
        step first. An SQLite or OS error propagates, with the delete already committed."""
        say = progress or (lambda _: None)
        started = time.perf_counter()
        rebuilt = []
        for table in FTS_TABLES:
            say(f"merging the {table} search index")
            self.conn.execute(f"INSERT INTO {table}({table}) VALUES('optimize')")
            if deleted_terms(self.conn, table):
                say(f"rebuilding the {table} search index: the merge left terms of deleted rows")
                self.conn.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
                rebuilt.append(table)
        say("compacting it (VACUUM)")
        self.conn.execute("VACUUM")
        emptied = self._empty_log()
        return Scrubbed(
            FTS_TABLES, tuple(rebuilt), emptied, round(time.perf_counter() - started, 2)
        )

    def _empty_log(self) -> bool:
        """Checkpoint the write-ahead log into the file and truncate it, without ever waiting while
        holding the write lock. A ``TRUNCATE`` checkpoint that meets a reader waits with the lock
        held, and a foreground write stalls behind it, so each attempt is made with no busy wait:
        a ``PASSIVE`` checkpoint copies what readers allow, and a ``TRUNCATE`` one finishes only if
        nothing is in the way. Between attempts the lock is free. Returns whether the log was
        emptied within :data:`CHECKPOINT_WAIT_MS`."""
        deadline = time.monotonic() + CHECKPOINT_WAIT_MS / 1000
        self.conn.execute("PRAGMA busy_timeout=0")
        try:
            while True:
                self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                if not self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    return True
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
        finally:
            self.conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")

    def try_write(self, sql: str, rows: list[tuple[Any, ...]], wait_ms: int | None = None) -> bool:
        """Run a write nothing depends on, a use count or a timestamp, for each of ``rows``, if the
        write lock comes within ``wait_ms`` (:data:`SHORT_WAIT_MS`); skip it and return False if
        it does not. All the rows commit together or none do. Inside a transaction the caller
        already holds, the write just runs."""
        if self.conn.in_transaction:
            self.conn.executemany(sql, rows)
            return True
        self.conn.execute(f"PRAGMA busy_timeout={SHORT_WAIT_MS if wait_ms is None else wait_ms}")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            if "locked" in str(e) or "busy" in str(e):
                return False
            raise
        finally:
            self.conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        try:
            self.conn.executemany(sql, rows)
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")
        return True

    def _has_fts5(self) -> bool:
        row = self.conn.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()
        return bool(row and row[0])

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def stats(self) -> dict[str, int]:
        q = self.conn.execute
        return {
            "turns": int(q("SELECT count(*) FROM turn").fetchone()[0]),
            "passages": int(q("SELECT count(*) FROM passage").fetchone()[0]),
            "sessions": int(q("SELECT count(DISTINCT session) FROM turn").fetchone()[0]),
            "beliefs_current": int(
                q(
                    "SELECT count(*) FROM belief WHERE valid_to IS NULL AND status='committed'"
                ).fetchone()[0]
            ),
            "beliefs_total": int(q("SELECT count(*) FROM belief").fetchone()[0]),
            "reviews_open": int(
                q("SELECT count(*) FROM review WHERE decision IS NULL").fetchone()[0]
            ),
        }

    def provenance(self, top: int = 5) -> dict[str, Any]:
        """Where the store came from: sessions, turns and current beliefs by the entrypoint that
        started the session, and the ``top`` project directories by sessions. A generator that
        wrote a large share of the store shows here without an audit.

        A belief counts under the entrypoint of the turn its source pointer names. One a person
        stated, or one whose citation no longer resolves to a turn, is not attributed to any
        entrypoint (``memware.ledger.orphaned_count`` and ``stale_turn_count`` account for the
        latter). A session whose turns carry two entrypoints counts once under each."""
        q = self.conn.execute
        groups: dict[str | None, dict[str, Any]] = {}
        for entrypoint, sessions, turns in q(
            "SELECT entrypoint, count(DISTINCT session), count(*) FROM turn GROUP BY entrypoint"
        ):
            groups[entrypoint] = {
                "entrypoint": entrypoint,
                "sessions": int(sessions),
                "turns": int(turns),
                "beliefs": 0,
            }
        # memware:session/<session>/turn/<id>, as memware.derive.source_pointer writes it
        for entrypoint, n in q(
            "SELECT t.entrypoint, count(*) FROM belief b JOIN turn t "
            "ON t.id = CAST(substr(b.source, instr(b.source, '/turn/') + 6) AS INTEGER) "
            "AND t.session = substr(b.source, 17, instr(b.source, '/turn/') - 17) "
            "WHERE b.valid_to IS NULL AND b.status='committed' "
            "AND b.source LIKE 'memware:session/%/turn/%' GROUP BY t.entrypoint"
        ):
            groups[entrypoint]["beliefs"] = int(n)
        by_dir: dict[str, set[str]] = {}
        for source, session in q("SELECT DISTINCT source, session FROM turn"):
            by_dir.setdefault(project_dir(source), set()).add(session)
        total = int(q("SELECT count(DISTINCT session) FROM turn").fetchone()[0])
        ranked = sorted(by_dir.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:top]
        return {
            "by_entrypoint": sorted(
                groups.values(),
                key=lambda g: (-g["sessions"], -g["turns"], g["entrypoint"] is None),
            ),
            "top_projects": [
                {
                    "directory": d,
                    "sessions": len(members),
                    "share": round(len(members) / total, 4) if total else None,
                }
                for d, members in ranked
            ],
        }

    def utilization(self, now: datetime | None = None) -> dict[str, Any]:
        """How much of the store is actually retrieved, read from the ``use_count`` and
        ``last_used`` columns that recall writes. A belief or turn counts once a search returned
        it; ``memware context`` (the prompt hook) injects without recording a use."""
        now = now or datetime.now(UTC)
        d7 = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        d30 = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent = (
            "count(CASE WHEN last_used >= ? THEN 1 END), "
            "count(CASE WHEN last_used >= ? THEN 1 END), max(last_used)"
        )
        b7, b30, b_last = self.conn.execute(f"SELECT {recent} FROM belief", (d7, d30)).fetchone()
        t7, t30, t_last, turns, ever = self.conn.execute(
            f"SELECT {recent}, count(*), count(CASE WHEN use_count > 0 THEN 1 END) FROM turn",
            (d7, d30),
        ).fetchone()
        last = max((x for x in (b_last, t_last) if x), default=None)
        age = age_hours(last, now)
        return {
            "beliefs_recalled_7d": int(b7),
            "beliefs_recalled_30d": int(b30),
            "turns_recalled_7d": int(t7),
            "turns_recalled_30d": int(t30),
            "turns_ever_recalled": int(ever),
            "turns_ever_recalled_share": round(ever / turns, 4) if turns else None,
            "last_recalled": last,
            "last_recalled_age_hours": None if age is None else round(age, 1),
        }
