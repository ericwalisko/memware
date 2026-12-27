"""The belief ledger: deterministic, bi-temporal supersession.

Every belief is a ``(subject, relation) -> value`` triple with a validity
interval ``[valid_from, valid_to)`` in *event time* (when it became true, i.e.
the timestamp of the evidence) and a ``recorded_at`` in *transaction time*.

The rule is deliberately simple and needs no model:

* same key, same value        -> reinforce (reliability rises, use is counted)
* same key, newer value       -> supersede: the incumbent gets ``valid_to``
* same key, older value       -> filed as history; the timeline stays consistent
* a less reliable challenger  -> parked as a candidate and sent to review

Because ordering is decided by ``valid_from`` and not by insertion order, the
end state is the same however the evidence arrives — a backfill can run in
any order, twice, or in batches.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import quote, quote_plus

from memware.residue import free_text_source
from memware.store import Store, now_iso
from memware.volatile import human_stated, volatility

_WS = re.compile(r"\s+")
_EDGE = re.compile(r"^[\s\"'`.,;:!?()\[\]{}]+|[\s\"'`.,;:!?()\[\]{}]+$")


def normalize(text: str) -> str:
    """Canonical form used for keys and value comparison."""
    return _WS.sub(" ", _EDGE.sub("", text.strip().lower()))


def make_key(subject: str, relation: str) -> str:
    return f"{normalize(subject)}|{normalize(relation)}"


class Policy(StrEnum):
    """What happens when a newer value challenges a committed belief."""

    AUTO = "auto"
    GATE_CONFLICTS = "gate_conflicts"
    AWAIT_CONFIRMATION = "await_confirmation"


class Outcome(StrEnum):
    CREATED = "created"
    REINFORCED = "reinforced"
    SUPERSEDED = "superseded"
    HISTORICAL = "historical"
    PENDING_REVIEW = "pending_review"


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    belief_id: int
    incumbent_id: int | None = None
    review_id: int | None = None


def confirmed_sql(alias: str = "belief") -> str:
    """A select-list column, ``confirmed``: 1 when a person confirmed the belief (see
    :func:`_confirm`). The injection gate reads it to treat that belief as human-stated."""
    return f"EXISTS (SELECT 1 FROM confirmation c WHERE c.belief_id = {alias}.id) AS confirmed"


def _confirm(store: Store, row: sqlite3.Row, source: str | None) -> None:
    """Record that a person stated a belief derive wrote. The belief row is not touched: its
    source still says where derive read it."""
    if not human_stated(row["reliability"], row["source"]):
        # Written in the transaction that writes the belief, which already holds the lock, so it
        # never waits on its own; outside one it waits briefly and is skipped when busy.
        store.try_write(
            "INSERT OR IGNORE INTO confirmation(belief_id, confirmed_at, source) VALUES (?,?,?)",
            [(row["id"], now_iso(), source)],
        )


def _current(store: Store, key: str) -> sqlite3.Row | None:
    row = store.conn.execute(
        "SELECT * FROM belief WHERE key=? AND valid_to IS NULL AND status='committed' "
        "ORDER BY valid_from DESC LIMIT 1",
        (key,),
    ).fetchone()
    return row  # type: ignore[no-any-return]


def _insert(
    store: Store,
    *,
    key: str,
    subject: str,
    relation: str,
    value: str,
    valid_from: str,
    valid_to: str | None,
    status: str,
    reliability: float,
    source: str | None,
) -> int:
    cur = store.conn.execute(
        "INSERT INTO belief(key,subject,relation,value,valid_from,valid_to,recorded_at,"
        "status,reliability,source) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            key,
            subject,
            relation,
            value,
            valid_from,
            valid_to,
            now_iso(),
            status,
            reliability,
            source,
        ),
    )
    return int(cur.lastrowid or 0)


def assert_belief(
    store: Store,
    subject: str,
    relation: str,
    value: str,
    *,
    valid_from: str | None = None,
    source: str | None = None,
    reliability: float = 0.5,
    policy: Policy = Policy.GATE_CONFLICTS,
) -> Result:
    """Record that ``subject relation value`` held from ``valid_from``.

    ``valid_from`` is ISO-8601 event time; it defaults to now. ``reliability``
    is in [0, 1] — use higher values for facts a human stated or that were
    verified against a source, lower for facts an agent inferred.
    """
    if not (0.0 <= reliability <= 1.0):
        raise ValueError("reliability must be within [0, 1]")
    key = make_key(subject, relation)
    vf = valid_from or now_iso()
    nv = normalize(value)
    conn = store.conn

    conn.execute("BEGIN IMMEDIATE")
    try:
        incumbent = _current(store, key)

        # 1. Same value as the incumbent: reinforce, never duplicate. A person restating what
        # derive wrote confirms it, which is how they keep a fact the injection gate left out.
        if incumbent is not None and normalize(incumbent["value"]) == nv:
            conn.execute(
                "UPDATE belief SET reliability=MAX(reliability, ?), use_count=use_count+1, "
                "valid_from=MIN(valid_from, ?) WHERE id=?",
                (reliability, vf, incumbent["id"]),
            )
            if human_stated(reliability, source):
                _confirm(store, incumbent, source)
            return Result(Outcome.REINFORCED, int(incumbent["id"]))

        # 2. Older evidence arriving late: file it into the timeline as history.
        if incumbent is not None and vf < incumbent["valid_from"]:
            successor = conn.execute(
                "SELECT id, valid_from FROM belief WHERE key=? AND valid_from>? "
                "AND status NOT IN ('rejected','retracted') ORDER BY valid_from ASC LIMIT 1",
                (key, vf),
            ).fetchone()
            predecessor = conn.execute(
                "SELECT id, value, valid_to, reliability, source FROM belief WHERE key=? "
                "AND valid_from<=? "
                "AND status NOT IN ('rejected','retracted') ORDER BY valid_from DESC LIMIT 1",
                (key, vf),
            ).fetchone()
            if predecessor is not None and normalize(predecessor["value"]) == nv:
                conn.execute(
                    "UPDATE belief SET use_count=use_count+1 WHERE id=?", (predecessor["id"],)
                )
                if human_stated(reliability, source):
                    _confirm(store, predecessor, source)
                return Result(Outcome.REINFORCED, int(predecessor["id"]))
            bid = _insert(
                store,
                key=key,
                subject=subject,
                relation=relation,
                value=value,
                valid_from=vf,
                valid_to=successor["valid_from"] if successor else None,
                status="committed",
                reliability=reliability,
                source=source,
            )
            if predecessor is not None and (
                predecessor["valid_to"] is None or predecessor["valid_to"] > vf
            ):
                conn.execute(
                    "UPDATE belief SET valid_to=?, superseded_by=? WHERE id=?",
                    (vf, bid, predecessor["id"]),
                )
            if successor is not None:
                conn.execute("UPDATE belief SET superseded_by=? WHERE id=?", (successor["id"], bid))
            return Result(Outcome.HISTORICAL, bid, int(incumbent["id"]))

        # 3. Brand-new key: commit.
        if incumbent is None:
            bid = _insert(
                store,
                key=key,
                subject=subject,
                relation=relation,
                value=value,
                valid_from=vf,
                valid_to=None,
                status="committed",
                reliability=reliability,
                source=source,
            )
            return Result(Outcome.CREATED, bid)

        # 4. Newer, different value: supersede or park for review.
        weaker = reliability < float(incumbent["reliability"])
        gate = policy is Policy.AWAIT_CONFIRMATION or (policy is Policy.GATE_CONFLICTS and weaker)
        if gate:
            bid = _insert(
                store,
                key=key,
                subject=subject,
                relation=relation,
                value=value,
                valid_from=vf,
                valid_to=None,
                status="candidate",
                reliability=reliability,
                source=source,
            )
            reason = (
                "challenges committed belief with lower reliability"
                if weaker
                else "policy requires confirmation"
            )
            cur = conn.execute(
                "INSERT INTO review(belief_id,incumbent_id,reason,opened_at) VALUES (?,?,?,?)",
                (bid, incumbent["id"], reason, now_iso()),
            )
            return Result(
                Outcome.PENDING_REVIEW, bid, int(incumbent["id"]), int(cur.lastrowid or 0)
            )

        bid = _insert(
            store,
            key=key,
            subject=subject,
            relation=relation,
            value=value,
            valid_from=vf,
            valid_to=None,
            status="committed",
            reliability=reliability,
            source=source,
        )
        conn.execute(
            "UPDATE belief SET valid_to=?, superseded_by=? WHERE id=?", (vf, bid, incumbent["id"])
        )
        return Result(Outcome.SUPERSEDED, bid, int(incumbent["id"]))
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        pass
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")


def approve(store: Store, review_id: int) -> Result:
    """Accept a candidate: it becomes the current belief, the incumbent is retired. A person
    decided, so a derived candidate counts as confirmed (see :func:`_confirm`)."""
    conn = store.conn
    conn.execute("BEGIN IMMEDIATE")
    try:
        rv = conn.execute(
            "SELECT * FROM review WHERE id=? AND decision IS NULL", (review_id,)
        ).fetchone()
        if rv is None:
            raise LookupError(f"no open review {review_id}")
        cand = conn.execute("SELECT * FROM belief WHERE id=?", (rv["belief_id"],)).fetchone()
        if cand["status"] != "candidate":
            raise NotApprovable(
                f"review {review_id}: its candidate is {cand['status']}, not pending"
            )
        if any(REDACTED in str(cand[c]) for c in _REDACTABLE):
            raise NotApprovable(f"review {review_id}: a prune redacted its candidate")
        incumbent = _current(store, cand["key"])
        if incumbent is not None and incumbent["id"] != cand["id"]:
            conn.execute(
                "UPDATE belief SET valid_to=?, superseded_by=? WHERE id=?",
                (cand["valid_from"], cand["id"], incumbent["id"]),
            )
        conn.execute("UPDATE belief SET status='committed' WHERE id=?", (cand["id"],))
        _confirm(store, cand, f"review #{review_id} approved")
        conn.execute(
            "UPDATE review SET decision='approved', decided_at=? WHERE id=?",
            (now_iso(), review_id),
        )
        return Result(
            Outcome.SUPERSEDED,
            int(cand["id"]),
            int(incumbent["id"]) if incumbent else None,
            review_id,
        )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")


def reject(store: Store, review_id: int) -> Result:
    """Refuse a candidate: it is closed at its own start and never surfaces."""
    conn = store.conn
    conn.execute("BEGIN IMMEDIATE")
    try:
        rv = conn.execute(
            "SELECT * FROM review WHERE id=? AND decision IS NULL", (review_id,)
        ).fetchone()
        if rv is None:
            raise LookupError(f"no open review {review_id}")
        conn.execute(
            "UPDATE belief SET status='rejected', valid_to=valid_from WHERE id=?",
            (rv["belief_id"],),
        )
        conn.execute(
            "UPDATE review SET decision='rejected', decided_at=? WHERE id=?",
            (now_iso(), review_id),
        )
        return Result(
            Outcome.REINFORCED, int(rv["incumbent_id"] or rv["belief_id"]), None, review_id
        )
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")


def current(store: Store, subject: str | None = None) -> list[dict[str, object]]:
    """Current, committed beliefs: no superseded or retracted value is among them. Each row
    carries ``confirmed`` (a person confirmed a derived belief) and ``volatile``, the class of a
    derived belief that was a measurement, a moving version or a status when recorded
    (:mod:`memware.volatile`), which no unsolicited injection includes."""
    sql = f"SELECT *, {confirmed_sql()} FROM belief WHERE valid_to IS NULL AND status='committed'"
    args: tuple[object, ...] = ()
    if subject is not None:
        sql += " AND key LIKE ?"
        args = (f"{normalize(subject)}|%",)
    sql += " ORDER BY subject, relation"
    return [{**dict(r), "volatile": volatility(r)} for r in store.conn.execute(sql, args)]


def history(store: Store, subject: str, relation: str) -> list[dict[str, object]]:
    """The full timeline for one key, oldest first, rejected candidates excluded. A retracted
    belief stays in it, with when and why it was retracted."""
    rows = store.conn.execute(
        "SELECT b.*, r.retracted_at, r.reason AS retracted_reason FROM belief b "
        "LEFT JOIN retraction r ON r.belief_id = b.id "
        "WHERE b.key=? AND b.status!='rejected' ORDER BY b.valid_from, b.id",
        (make_key(subject, relation),),
    )
    return [dict(r) for r in rows]


_SESSION_POINTER = re.compile(r"^memware:session/(.+)/turn/(\d+)$")


def pointer_session(source: object) -> str | None:
    """The session a derived belief cites, from a source written by
    :func:`memware.derive.source_pointer`; None for any other source, such as the free text a
    person passes to ``remember`` or ``assert``."""
    m = _SESSION_POINTER.match(source) if isinstance(source, str) else None
    return m.group(1) if m else None


def pointer_turn(source: object) -> int | None:
    """The turn id a derived belief cites; None for any other source, mirroring
    :func:`pointer_session`."""
    m = _SESSION_POINTER.match(source) if isinstance(source, str) else None
    return int(m.group(2)) if m else None


def highest_cited_turn(conn: sqlite3.Connection) -> int:
    """The highest turn id any belief cites, whatever its status; 0 when none cites one. A source is
    free text, so a number no store could reach is ignored: ids carry on from the one returned, and
    SQLite's end at 2**63 - 1."""
    rows = conn.execute("SELECT source FROM belief WHERE source LIKE 'memware:session/%'")
    cited = (pointer_turn(r[0]) or 0 for r in rows)
    return max((n for n in cited if n < 2**53), default=0)


@dataclass(frozen=True)
class Retraction:
    """What a retraction does, or would do. Rows are belief rows as dicts.

    ``reopen`` and ``relink`` repair supersessions a retracted belief made. A reopened
    predecessor becomes current again. A relinked one stays closed, now at the next belief
    that survives, because the retracted belief had itself been superseded. ``kept`` lists
    beliefs whose source names one of the sessions but is not a session pointer: a person
    stated them, so they are never retracted."""

    sessions: list[str]
    retract: list[dict[str, Any]]
    reopen: list[dict[str, Any]]
    relink: list[dict[str, Any]]
    kept: list[dict[str, Any]]
    reasons: dict[int, str] = field(default_factory=dict)
    """Why each belief is retracted, by id, when a person chose it rather than its session
    leaving the index (:func:`plan_belief_retraction`)."""


def _cited_sessions(store: Store) -> dict[str, list[dict[str, Any]]]:
    """Committed beliefs whose source is a session pointer, by the session it names."""
    out: dict[str, list[dict[str, Any]]] = {}
    for r in store.conn.execute(
        "SELECT * FROM belief WHERE status='committed' AND source LIKE 'memware:session/%' "
        "ORDER BY id"
    ):
        session = pointer_session(r["source"])
        if session is not None:
            out.setdefault(session, []).append(dict(r))
    return out


def _indexed(store: Store, session: str) -> bool:
    row = store.conn.execute("SELECT 1 FROM turn WHERE session=? LIMIT 1", (session,)).fetchone()
    return row is not None


def orphaned_count(store: Store) -> int:
    """Committed beliefs citing a session that has no turn left in the store. This is the
    retractable kind: ``memware beliefs retract --orphaned`` acts on exactly these."""
    return sum(len(rows) for s, rows in _cited_sessions(store).items() if not _indexed(store, s))


def stale_turn_count(store: Store) -> int:
    """Committed beliefs citing a turn id that no longer exists, though the session it belongs
    to is still indexed. This is not ``orphaned_count``: the session was re-indexed and its
    turns renumbered, so the citation dangles while the evidence itself is still in the store.
    Nothing retracts these yet — there is no repair command."""
    total = 0
    for session, rows in _cited_sessions(store).items():
        if not _indexed(store, session):
            continue
        turn_ids = {
            row[0] for row in store.conn.execute("SELECT id FROM turn WHERE session=?", (session,))
        }
        total += sum(1 for r in rows if pointer_turn(r["source"]) not in turn_ids)
    return total


def _next_surviving(store: Store, start: int | None, gone: set[int]) -> sqlite3.Row | None:
    """The first belief along the ``superseded_by`` chain from ``start`` that is committed
    and not in ``gone``."""
    seen: set[int] = set()
    nxt = start
    while nxt is not None and nxt not in seen:
        seen.add(nxt)
        row = store.conn.execute(
            "SELECT id, valid_from, status, superseded_by FROM belief WHERE id=?", (nxt,)
        ).fetchone()
        if row is None:
            return None
        if row["id"] not in gone and row["status"] == "committed":
            return row  # type: ignore[no-any-return]
        nxt = row["superseded_by"]
    return None


def plan_retraction(store: Store, sessions: list[str] | None = None) -> Retraction:
    """Read-only: the committed beliefs derived from ``sessions``, and the supersession repairs
    retracting them needs. ``None`` means every session a belief cites that has no turn left in
    the store. Explicit sessions are taken as given, so a prune can plan before it deletes."""
    cited = _cited_sessions(store)
    targets = sorted(
        (s for s in cited if not _indexed(store, s)) if sessions is None else set(sessions)
    )
    retract = sorted((r for s in targets for r in cited.get(s, [])), key=lambda r: r["id"])
    reopen, relink = _repairs(store, retract)

    kept: list[dict[str, Any]] = []
    if targets:
        for b in store.conn.execute(
            "SELECT * FROM belief WHERE status='committed' AND source IS NOT NULL ORDER BY id"
        ):
            if pointer_session(b["source"]) is None and any(s in b["source"] for s in targets):
                kept.append(dict(b))
    return Retraction(targets, retract, reopen, relink, kept)


def plan_belief_retraction(store: Store, reasons: dict[int, str]) -> Retraction:
    """Read-only: the current, committed beliefs ``reasons`` names by id, each to be retracted
    for its reason. An id that names no current committed belief is left out of ``retract``: a
    superseded belief already reaches no prompt, and retracting it would move the end of its
    interval, which is history.

    Nothing is reopened or relinked. These beliefs were chosen because they no longer hold, not
    because their evidence is gone: each was true when recorded, and a value one superseded is
    older still, so it stays closed where it was."""
    ids = sorted(set(reasons))
    marks = ",".join("?" * len(ids))
    rows = [
        dict(r)
        for r in store.conn.execute(
            f"SELECT * FROM belief WHERE status='committed' AND valid_to IS NULL "
            f"AND id IN ({marks}) ORDER BY id",
            ids,
        )
    ]
    return Retraction([], rows, [], [], [], {r["id"]: reasons[r["id"]] for r in rows})


def _repairs(
    store: Store, retract: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(reopen, relink): the supersessions retracting ``retract`` leaves to repair."""
    gone = {r["id"] for r in retract}
    reopen: list[dict[str, Any]] = []
    relink: list[dict[str, Any]] = []
    for r in retract:
        for p in store.conn.execute(
            "SELECT * FROM belief WHERE superseded_by=? AND status='committed' ORDER BY id",
            (r["id"],),
        ):
            if p["id"] in gone:
                continue  # retracted too: its own predecessor is repaired past it
            repair = {**dict(p), "was_superseded_by": r["id"]}
            nxt = _next_surviving(store, r["superseded_by"], gone)
            if nxt is None:
                reopen.append({**repair, "valid_to": None, "superseded_by": None})
            else:
                relink.append({**repair, "valid_to": nxt["valid_from"], "superseded_by": nxt["id"]})
    return reopen, relink


def apply_retraction(store: Store, plan: Retraction, *, reason: str) -> None:
    """Carry out ``plan``. The caller holds the write transaction and planned inside it.

    A retracted belief is closed at its own start, as a rejected candidate is, and keeps its
    row, so ``history`` still shows it. No belief row is deleted; a prune rewrites one only to
    redact its text (:func:`redact`)."""
    conn, ts = store.conn, now_iso()
    notes: dict[int, list[str]] = {}
    for p in plan.reopen:
        conn.execute("UPDATE belief SET valid_to=NULL, superseded_by=NULL WHERE id=?", (p["id"],))
        notes.setdefault(p["was_superseded_by"], []).append(f"reopened #{p['id']}")
    for p in plan.relink:
        conn.execute(
            "UPDATE belief SET valid_to=?, superseded_by=? WHERE id=?",
            (p["valid_to"], p["superseded_by"], p["id"]),
        )
        notes.setdefault(p["was_superseded_by"], []).append(
            f"relinked #{p['id']} to #{p['superseded_by']}"
        )
    for r in plan.retract:
        conn.execute(
            "UPDATE belief SET status='retracted', valid_to=valid_from WHERE id=?", (r["id"],)
        )
        why = plan.reasons.get(r["id"]) or (
            f"session {pointer_session(r['source'])} is no longer indexed ({reason})"
        )
        conn.execute(
            "INSERT OR REPLACE INTO retraction(belief_id, retracted_at, reason) VALUES (?,?,?)",
            (r["id"], ts, "; ".join([why, *notes.get(r["id"], [])])),
        )


REDACTED = "[removed]"
"""What ``memware prune --apply`` writes in a belief in place of the text it removes."""

REDACT_REASON = "memware prune: text redacted (value withheld)"
"""The retraction reason of a committed belief a prune redacted, and the note on a review it
closes."""

REDACT_MAX_BELIEFS = 20
"""The most beliefs an applied prune redacts without ``--allow-broad-redaction``. A pasted secret
reaches a few beliefs: those derive filed from the sessions that quoted it and any a person wrote.
A word reaches many: on a synthetic ledger of 330 beliefs, ``api`` reached 157 and ``memware``
310. Past this many the text is more likely a word than a secret, and a rewrite of every belief
naming it cannot be undone."""

REDACT_MIN_CHARS = 6
"""The shortest text an applied prune redacts beliefs for without ``--allow-broad-redaction``.
Credentials are longer; ``a``, ``api``, ``key`` and ``token`` are not credentials, and they match
inside other words. Six still admits a short password such as ``hunter2``."""

_REDACTABLE = ("subject", "relation", "value")


@dataclass(frozen=True)
class Redaction:
    """What :func:`redact` does, or would do. Ids only: the text is usually a secret."""

    beliefs: list[int]
    """Beliefs, in any status, whose subject, relation, value or free-text source holds the text."""
    retracted: list[int]
    """Those that were committed, which the redaction retracts."""
    confirmations: list[int]
    """Beliefs whose confirmation's free-text source holds the text."""
    reviews: list[int] = field(default_factory=list)
    """Open reviews whose candidate or incumbent it rewrites, which it closes."""

    @property
    def rewrites(self) -> int:
        """Beliefs whose row or confirmation it rewrites."""
        return len(set(self.beliefs) | set(self.confirmations))


class NotApprovable(LookupError):
    """A review whose candidate cannot become a belief: retracted, rejected, or redacted by a prune.
    A ``LookupError``, so a review sync skips it as it skips a review already decided."""


class RedactionRefused(ValueError):
    """An applied redaction too broad to be a secret's; see :func:`redaction_refusal`."""

    def __init__(self, reason: str, redaction: Redaction) -> None:
        super().__init__(reason)
        self.redaction = redaction


def redaction_refusal(redaction: Redaction, text: str) -> str | None:
    """Why an applied prune should refuse this redaction, or None. It refuses when the redaction
    would rewrite more than :data:`REDACT_MAX_BELIEFS` beliefs, or any belief for a text shorter
    than :data:`REDACT_MIN_CHARS`: whole, never in part, and never on a dry run, which only says.
    The length is of what :func:`redact` matches: the visible characters, composed, so invisible
    padding or decomposed letters cannot make a short text pass as a long one."""
    n = redaction.rewrites
    if n > REDACT_MAX_BELIEFS:
        return f"it would redact {n:,} beliefs, more than {REDACT_MAX_BELIEFS}"
    length = len(_visible_secret(text))
    if n and length < REDACT_MIN_CHARS:
        return (
            f"the text is {length} characters, shorter than {REDACT_MIN_CHARS}, and it would "
            f"redact {n:,} belief{'' if n == 1 else 's'}"
        )
    return None


_INVISIBLE = "\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff"
_GAP = f"[{_INVISIBLE}]*"


def _visible_secret(text: str) -> str:
    """``text`` composed (NFC), without the invisible (format) characters it holds."""
    core = "".join(c for c in text if unicodedata.category(c) != "Cf")
    return unicodedata.normalize("NFC", core)


def _char_forms(c: str) -> str:
    """One character of a secret as a pattern: itself, decomposed, and its fullwidth form."""
    forms = {c, unicodedata.normalize("NFD", c)}
    if "!" <= c <= "~":
        forms.add(chr(ord(c) + 0xFEE0))
    return "(?:" + "|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True)) + ")"


def _percent_forms(core: str) -> list[str]:
    """``core`` percent-encoded as URLs and connection strings carry it, hex digits in either case."""
    out = []
    for encoded in (quote(core, safe=""), quote(core, safe="!'()*"), quote_plus(core, safe="")):
        if encoded == core:
            continue
        pieces = re.split(r"(%[0-9A-F]{2})", encoded)
        pattern = "".join(
            f"%[{p[1]}{p[1].lower()}][{p[2]}{p[2].lower()}]" if p.startswith("%") else re.escape(p)
            for p in pieces
        )
        if pattern not in out:
            out.append(pattern)
    return out


def secret_pattern(text: str) -> re.Pattern[str]:
    """What :func:`redact` matches for ``text``: its visible characters in order, each as given,
    composed or decomposed (NFC, NFD) or in fullwidth form (NFKC folds those back), with any
    invisible character between them; or the whole of it percent-encoded. Case is kept: a secret is
    case-sensitive. A text with nothing visible matches nothing."""
    core = _visible_secret(text)
    if not core:
        return re.compile(r"(?!)")
    spelled = _GAP.join(_char_forms(c) for c in core)
    return re.compile("|".join([spelled, *_percent_forms(core)]))


def _holds(field_text: object, pattern: re.Pattern[str], prefix: bool) -> bool:
    if not isinstance(field_text, str):
        return False
    return bool(pattern.match(field_text) if prefix else pattern.search(field_text))


def _redacted(text: str | None, pattern: re.Pattern[str], prefix: bool) -> str | None:
    if text is None:
        return None
    if prefix:
        m = pattern.match(text)
        return REDACTED + text[m.end() :] if m else text
    return pattern.sub(REDACTED, text)


def redact(store: Store, text: str, *, prefix: bool = False, apply: bool = False) -> Redaction:
    """Replace ``text`` with :data:`REDACTED` in every belief row that holds it, whatever its
    status, human-stated or derived: removing a secret outranks the rule that a prune never touches
    what a person stated. Matching is case-sensitive, anywhere in a field, or with ``prefix`` only
    at its start, as the prune's selector matches turns, and it sees through the forms one secret
    takes in text (:func:`secret_pattern`): composed or decomposed, fullwidth, percent-encoded, or
    split by an invisible character. The subject, relation and
    value are rewritten, and so is a source when it is free text; a source memware wrote, such as
    derive's session pointer, is never matched or rewritten (:func:`memware.residue.free_text_source`).
    The key follows a rewritten subject or relation, and a confirmation's free-text source is
    rewritten the same way.

    A committed belief is also retracted, with :data:`REDACT_REASON`, by its status alone: its
    ``valid_to``, ``superseded_by`` and every other link stay as they are, and no predecessor is
    reopened, because the value was not shown wrong, only secret. A belief already retracted
    keeps its retraction. An open review whose candidate or incumbent is rewritten is closed, with
    the decision ``redacted``, so a redacted candidate cannot be approved over the belief it
    challenged. No row is deleted and none is merged, even one the redaction makes identical to
    another. ``belief_fts`` follows through its update trigger.

    Without ``apply`` nothing is written. The caller holds the write transaction and checks
    :func:`redaction_refusal` first."""
    conn = store.conn
    pattern = secret_pattern(text)
    rows = [  # every row: SQL cannot match the forms; a ledger is thousands of rows, not millions
        r
        for r in conn.execute(
            f"SELECT id, key, status, source, {', '.join(_REDACTABLE)} FROM belief ORDER BY id"
        )
        if any(_holds(r[c], pattern, prefix) for c in _REDACTABLE)
        or (free_text_source(r["source"]) and _holds(r["source"], pattern, prefix))
    ]
    confirmations = [
        c
        for c in conn.execute("SELECT belief_id, source FROM confirmation ORDER BY belief_id")
        if free_text_source(c["source"]) and _holds(c["source"], pattern, prefix)
    ]
    ids = [int(r["id"]) for r in rows]
    reviews = [
        int(rv[0])
        for rv in conn.execute(
            f"SELECT id FROM review WHERE decision IS NULL AND (belief_id IN ({','.join('?' * len(ids))}) "
            f"OR incumbent_id IN ({','.join('?' * len(ids))})) ORDER BY id",
            [*ids, *ids],
        )
    ]
    plan = Redaction(
        ids,
        [int(r["id"]) for r in rows if r["status"] == "committed"],
        [int(c["belief_id"]) for c in confirmations],
        reviews,
    )
    if not apply:
        return plan
    ts = now_iso()
    for r in rows:
        new = {c: _redacted(r[c], pattern, prefix) for c in _REDACTABLE}
        source = (
            _redacted(r["source"], pattern, prefix)
            if free_text_source(r["source"])
            else r["source"]
        )
        rekeyed = (new["subject"], new["relation"]) != (r["subject"], r["relation"])
        key = make_key(str(new["subject"]), str(new["relation"])) if rekeyed else r["key"]
        conn.execute(
            "UPDATE belief SET subject=?, relation=?, value=?, source=?, key=? WHERE id=?",
            (new["subject"], new["relation"], new["value"], source, key, r["id"]),
        )
        if r["status"] == "committed":
            conn.execute("UPDATE belief SET status='retracted' WHERE id=?", (r["id"],))
            conn.execute(
                "INSERT OR IGNORE INTO retraction(belief_id, retracted_at, reason) VALUES (?,?,?)",
                (r["id"], ts, REDACT_REASON),
            )
    for c in confirmations:
        conn.execute(
            "UPDATE confirmation SET source=? WHERE belief_id=?",
            (_redacted(c["source"], pattern, prefix), c["belief_id"]),
        )
    for review_id in reviews:
        conn.execute(
            "UPDATE review SET decision='redacted', decided_at=?, reason=reason || ? WHERE id=?",
            (ts, f"; closed: {REDACT_REASON}", review_id),
        )
    return plan


def retract(
    store: Store,
    sessions: list[str] | None = None,
    *,
    reason: str,
    apply: bool = False,
    beliefs: dict[int, str] | None = None,
) -> Retraction:
    """Retract the committed beliefs derived from ``sessions`` (``None``: every session no
    longer indexed) and repair the supersessions they made; or, given ``beliefs`` (id -> why),
    exactly those beliefs, reopening nothing (:func:`plan_belief_retraction`). Without ``apply``
    nothing is written, and the result says what would be done."""
    conn = store.conn
    conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
    try:
        plan = (
            plan_retraction(store, sessions)
            if beliefs is None
            else plan_belief_retraction(store, beliefs)
        )
        if apply:
            apply_retraction(store, plan, reason=reason)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")
    return plan


def touch(store: Store, belief_ids: list[int]) -> bool:
    """Record a retrieval (the testing effect): used beliefs rank higher later. Recall runs in the
    foreground, so the count is skipped, and False returned, when another writer holds the lock
    past :data:`memware.store.SHORT_WAIT_MS` (:meth:`memware.store.Store.try_write`)."""
    if not belief_ids:
        return True
    ts = now_iso()
    return store.try_write(
        "UPDATE belief SET use_count=use_count+1, last_used=? WHERE id=?",
        [(ts, i) for i in belief_ids],
    )
