"""``memware derive`` — the transcript → belief pass.

The provider is stubbed almost everywhere: these pin the DETERMINISTIC half, which is the
half that decides what reaches the ledger. The model can only ever propose. The Claude Code
provider is exercised against a fake ``claude`` on PATH, so its envelope parsing, its
subscription-only environment and its usage-limit exit are real.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import stat
import sys
import time
from pathlib import Path

import pytest

from memware import derive as md
from memware.cli import main
from memware.ledger import assert_belief
from memware.store import Store

TURNS = [
    (1, "s-old", 1, "2026-08-01T10:00:00Z", "user", "The engine is pinned at 0.11.0."),
    (2, "s-old", 2, "2026-08-01T10:01:00Z", "assistant", "Understood."),
    (
        3,
        "s-new",
        1,
        "2026-09-01T09:00:00Z",
        "user",
        "We switched to deepseek-v4-flash. The proxy lives at 127.0.0.1:3119.",
    ),
    (4, "s-new", 2, "2026-09-01T09:05:00Z", "assistant", "Nothing notable here."),
    (5, "s-tool", 1, "2026-09-01T09:10:00Z", "tool", "The tool output is now large."),
]


@pytest.fixture()
def db(tmp_path: Path) -> str:
    """A real store (WAL, migrated) with three sessions; ids ascend so a watermark can cut."""
    path = tmp_path / "scratch.db"
    with Store(path) as s:
        s.conn.executemany(
            "INSERT INTO turn(id,session,seq,ts,role,text,source,harness) "
            "VALUES (?,?,?,?,?,?,?,'claude-code')",
            [(*row, f"f{row[0]}.jsonl") for row in TURNS],
        )
        s.conn.commit()
    return str(path)


class StubProvider:
    """Returns canned model output; records what it was asked."""

    name = "stub"
    chunk = 8

    def __init__(self, answers):
        self.answers = answers
        self.prompts = []
        self.usage = md.Usage()

    def describe(self):
        return "stub"

    def complete(self, system, user, timeout=120):
        self.prompts.append(user)
        self.usage.calls += 1
        return json.dumps(self.answers.pop(0))


def stub(monkeypatch, answers, **attrs):
    prov = StubProvider(answers)
    for k, v in attrs.items():
        setattr(prov, k, v)
    monkeypatch.setattr(md, "make_provider", lambda name, env, model=None: prov)
    return prov


KEEP_ENGINE = {
    "n": 1,
    "anchor": "The engine is pinned at 0",
    "keep": True,
    "subject": "the engine",
    "relation": "pinned version",
    "value": "0.11.0",
}
KEEP_PROXY = {
    "n": 2,
    "anchor": "We switched to deepseek v4 flash",
    "keep": True,
    "subject": "the proxy",
    "relation": "address",
    "value": "127.0.0.1:3119",
}


# ── evidence is never rewritten ─────────────────────────────────────────
def test_source_db_is_opened_read_only(db):
    conn = md.open_readonly(db)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("UPDATE turn SET text='rewritten' WHERE id=1")
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM turn WHERE id=1")
    assert conn.execute("SELECT text FROM turn WHERE id=1").fetchone()[0].endswith("0.11.0.")
    conn.close()


def test_open_readonly_works_without_wal_side_files(db):
    """A WAL store between writers has no -wal/-shm; a mode=ro URI open fails there on
    some SQLite builds. query_only does not."""
    for f in (db + "-wal", db + "-shm"):
        if os.path.exists(f):
            os.remove(f)
    conn = md.open_readonly(db)
    assert conn.execute("SELECT count(*) FROM turn").fetchone()[0] == 5
    conn.close()


def test_open_readonly_refuses_a_missing_database(tmp_path):
    with pytest.raises(FileNotFoundError):
        md.open_readonly(str(tmp_path / "nope.db"))


# ── only sessions with new turns ────────────────────────────────────────
def test_sessions_with_new_turns_respects_the_watermark(db):
    conn = md.open_readonly(db)
    assert md.sessions_with_new_turns(conn, 0) == (["s-old", "s-new"], None)
    assert md.sessions_with_new_turns(conn, 2) == (["s-new"], None)
    assert md.sessions_with_new_turns(conn, 5) == ([], None)
    assert "s-tool" not in md.sessions_with_new_turns(conn, 0)[0]
    # Past the cap the run ends just before the first session it leaves out.
    assert md.sessions_with_new_turns(conn, 0, max_sessions=1) == (["s-old"], 2)
    assert md.sessions_with_new_turns(conn, 0, max_sessions=2) == (["s-old", "s-new"], None)
    assert md.max_turn_id(conn) == 4  # the tool turn is not evidence
    assert [r["id"] for r in md.new_turns(conn, "s-new", 3)] == [4]
    conn.close()


# ── the watermark ───────────────────────────────────────────────────────
def test_state_lives_beside_its_own_database(tmp_path):
    assert md.state_path("~/.memware/memware.db").name == "memware.db.derive.json"
    assert md.state_path(str(tmp_path / "scratch.db")).parent == tmp_path


def test_state_round_trips_and_tolerates_junk(tmp_path):
    p = tmp_path / "s.json"
    assert md.load_state(p)["watermark"] == 0
    md.save_state(p, {"watermark": 41, "runs": 2, "last_run": "2026-09-03T00:00:00Z"})
    assert md.load_state(p)["watermark"] == 41
    p.write_text("{not json")
    assert md.load_state(p)["watermark"] == 0


# ── the deterministic backstop ──────────────────────────────────────────
REGION = (
    "We switched the deriver to deepseek-v4-flash. "
    "The proxy lives at 127.0.0.1:3119 and answers on /v1."
)


def _item(**kw):
    base = {
        "n": 1,
        "anchor": "We switched the deriver to deepseek",
        "keep": True,
        "subject": "the deriver",
        "relation": "model",
        "value": "deepseek-v4-flash",
    }
    base.update(kw)
    return base


def test_a_grounded_triple_is_admitted():
    cand, why = md.validate(_item(), REGION)
    assert why is None
    assert cand == {"subject": "the deriver", "relation": "model", "value": "deepseek-v4-flash"}


@pytest.mark.parametrize(
    "bad, reason_fragment",
    [
        (_item(value="deepseek-v4-flash-20260901"), "NOT GROUNDED"),  # a hallucinated version
        (_item(value="gemini-3.1-flash-lite"), "NOT GROUNDED"),
        (_item(value="run the tests then report"), "task instruction"),
        (_item(subject="it"), "deictic"),
        (_item(value="this"), "deictic"),
        (_item(subject=""), "incomplete"),
        (_item(relation="is the model that we now use for the deriver"), "relation too long"),
        (_item(subject="x" * 200), "subject too long"),
        (_item(keep=False), "model rejected"),
        (_item(anchor="Something else entirely about backups now"), "MISALIGNED"),
    ],
)
def test_the_backstop_refuses(bad, reason_fragment):
    cand, why = md.validate(bad, REGION)
    assert cand is None
    assert reason_fragment in why


def test_grounded_ignores_function_words():
    assert md.grounded("deepseek-v4-flash", REGION)
    assert md.grounded("the proxy is at 127.0.0.1:3119", REGION)
    assert not md.grounded("127.0.0.1:3120", REGION)
    assert not md.grounded("", REGION)


def test_source_pointer_and_event_time():
    assert md.source_pointer("abc-123", 77) == "memware:session/abc-123/turn/77"
    assert md.valid_from_of({"ts": "2026-09-01T09:00:00.123Z"}) == "2026-09-01T09:00:00Z"
    assert md.valid_from_of({"ts": ""}) is None
    assert md.valid_from_of({"ts": "not a timestamp"}) is None


@pytest.mark.parametrize(
    "text, want",
    [
        ("Never ship to the U.S. without a compliance review.", 1),
        ("Always flush the buffer (e.g. before a fork) or you lose writes.", 1),
        ("The build passed. Never merge without a review. We shipped.", 3),
    ],
)
def test_split_sentences_respects_abbreviations(text, want):
    assert len(md.split_sentences(text)) == want


def test_region_keeps_the_neighbouring_sentence():
    text = "The proxy moved last night. It is now on 127.0.0.1:3119. Everyone should update."
    regions = md.regions_from_texts([text])
    assert (
        regions and "The proxy moved last night." in regions[0] and "127.0.0.1:3119" in regions[0]
    )


def test_parse_model_json_strips_fences_and_salvages():
    assert md.parse_model_json('```json\n[{"n": 1}]\n```') == [{"n": 1}]
    assert [o["n"] for o in md.parse_model_json('[{"n": 1, "keep": true},, {"n": 2}]')] == [1, 2]
    with pytest.raises(ValueError):
        md.parse_model_json("I could not find any facts in these excerpts.")


@pytest.mark.parametrize(
    "reply",
    [
        'Excerpt 1 is a checklist item ("- [ ] run the tests"), nothing durable.',
        "- [ ] run the tests",
        "- [] run the tests",
        "The excerpt only declares `items[]`.",
    ],
)
def test_empty_brackets_in_prose_are_not_an_answer(reply):
    with pytest.raises(ValueError, match="no usable JSON"):
        md.parse_model_json(reply)


@pytest.mark.parametrize(
    "reply",
    [
        "[]",
        "[\n]",
        "```json\n[]\n```",
        "No durable facts in these excerpts.\n\n[]",
        "Nothing durable: []",
        "Nothing durable - [] for both excerpts.",
        "[]\n\nBoth excerpts are snapshots.",
        "Here is the result:\n```json\n[]\n```\nNothing qualified.",
        "Here is the result:\n```json[]```",
        "Nothing durable: _[]_",
    ],
)
def test_a_plain_empty_array_is_an_answer_with_prose_around_it(reply):
    assert md.parse_model_json(reply) == []


def test_reliability_stays_below_a_human_stated_belief():
    """0.5 is what makes gate_conflicts route a challenge to review."""
    assert md.RELIABILITY == 0.5
    assert md.POLICY.value == "gate_conflicts"


PORTS = [("proxy", "3119"), ("gateway", "8443"), ("metrics", "9100")]


# ── batching: regions from every session go to the provider in provider-sized chunks ──
def test_regions_are_batched_across_sessions_by_the_providers_chunk(db, monkeypatch):
    prov = stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    rc = main(["--db", db, "derive"])
    assert rc == 0
    assert prov.usage.calls == 1, "two sessions' excerpts fit one call at chunk 24"
    assert "[1] " in prov.prompts[0] and "[2] " in prov.prompts[0]


def test_small_chunks_mean_more_calls_each_numbered_from_1(db, monkeypatch, capsys):
    """A model shown [9] to [16] tends to answer 1 to 8, which are another call's excerpts."""
    prov = stub(monkeypatch, [[KEEP_ENGINE], [{**KEEP_PROXY, "n": 1}]], chunk=1)
    assert main(["--db", db, "derive"]) == 0
    assert prov.usage.calls == 2
    assert all(p.startswith("[1] ") for p in prov.prompts)
    out = capsys.readouterr().out
    assert "0.11.0" in out and "127.0.0.1:3119" in out


def test_the_second_calls_answers_land_on_its_own_excerpts():
    regions = [f"The {name} port is now set to {port}." for name, port in PORTS]
    keep = [
        _keep(n, region, f"{name} port", "set to", port)
        for n, region, (name, port) in zip((1, 2, 1), regions, PORTS, strict=True)
    ]
    prov = StubProvider([keep[:2], keep[2:]])
    prov.chunk = 2
    got = md.derive_triples(prov, regions)
    assert [(i, c and c["value"], why) for i, c, why in got] == [
        (i, port, None) for i, (_, port) in enumerate(PORTS)
    ]


# ── dry run, apply, and the watermark ───────────────────────────────────
def test_dry_run_writes_nothing_and_does_not_advance(db, tmp_path, monkeypatch, capsys):
    stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    state = tmp_path / "state.json"
    assert main(["--db", db, "derive", "--state", str(state)]) == 0
    out = capsys.readouterr().out
    assert not state.exists()
    assert (
        "dry run" in out and "NOT advanced" in out and "the engine | pinned version = 0.11.0" in out
    )
    with Store(db) as s:
        assert s.conn.execute("SELECT count(*) FROM belief").fetchone()[0] == 0


def test_apply_writes_through_the_ledger_and_advances_the_watermark(
    db, tmp_path, monkeypatch, capsys
):
    stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    state = tmp_path / "state.json"
    assert main(["--db", db, "derive", "--state", str(state), "--apply"]) == 0
    assert json.loads(state.read_text())["watermark"] == 4
    assert "created=2" in capsys.readouterr().out
    with Store(db) as s:
        rows = s.conn.execute(
            "SELECT subject, relation, value, source, reliability, valid_from FROM belief ORDER BY id"
        ).fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("the engine", "pinned version", "0.11.0"),
        ("the proxy", "address", "127.0.0.1:3119"),
    ]
    assert rows[0][3] == "memware:session/s-old/turn/1" and rows[0][4] == 0.5
    assert rows[0][5].startswith("2026-08-01T10:00:00")
    # a second run has nothing new and must cost nothing
    prov = stub(monkeypatch, [])
    assert main(["--db", db, "derive", "--state", str(state), "--apply"]) == 0
    assert prov.usage.calls == 0


# ── a failed model call never moves the watermark past its excerpts ────
class FailingOn(StubProvider):
    """Raises on every call whose prompt holds ``fail_on``; answers the rest."""

    def __init__(self, answers, fail_on):
        super().__init__(answers)
        self.fail_on = fail_on

    def complete(self, system, user, timeout=120):
        if self.fail_on in user:
            raise OSError("endpoint down")
        return super().complete(system, user, timeout)


def failing(monkeypatch, answers, fail_on, chunk):
    prov = FailingOn(answers, fail_on)
    prov.chunk = chunk
    monkeypatch.setattr(md, "make_provider", lambda name, env, model=None: prov)
    monkeypatch.setattr(md.time, "sleep", lambda *_: None)
    return prov


def beliefs(db: str) -> list[str]:
    with Store(db) as s:
        return [r[0] for r in s.conn.execute("SELECT value FROM belief ORDER BY id")]


UNUSABLE = {
    "prose": "I found no facts here.",
    "prose-citing-an-excerpt": "Excerpt [1] is a task instruction, so nothing in it is durable.",
    "numbers-as-text": '[{"n": "1", "keep": false}]',
    "other-excerpts": '[{"n": 99, "keep": false}]',
    "checkbox": "Excerpt 1 is a checklist item (- [ ] run the tests), nothing durable.",
}


@pytest.mark.parametrize("failure", ["network", "http-500", *UNUSABLE])
def test_a_provider_failure_fails_the_run_and_advances_nothing(db, tmp_path, monkeypatch, failure):
    import urllib.error

    def urlopen(req, timeout=0):
        if failure == "network":
            raise urllib.error.URLError("connection refused")
        if failure == "http-500":
            raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, None)
        reply = {"choices": [{"message": {"content": UNUSABLE[failure]}}]}
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("OPENAI_MODEL", "m")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setattr(md.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(md.time, "sleep", lambda *_: None)
    state = tmp_path / "state.json"
    assert _derive(db, state, "--provider", "openai", "--apply") == md.EXIT_FAIL
    saved = json.loads(state.read_text())
    assert saved["watermark"] == 0 and saved["runs"] == 0 and saved["last_run"] is None
    assert saved["last_error"] == "ExtractionIncomplete"
    assert beliefs(db) == []


def test_a_failed_chunk_keeps_the_finished_ones_and_is_retried(db, tmp_path, monkeypatch):
    failing(monkeypatch, [[KEEP_ENGINE]], fail_on="deepseek", chunk=1)
    state = tmp_path / "state.json"
    assert _derive(db, state, "--apply") == md.EXIT_FAIL
    assert beliefs(db) == ["0.11.0"]
    saved = json.loads(state.read_text())
    assert saved["watermark"] == 2 and saved["runs"] == 0  # turn 3 is the one that failed
    prov = stub(monkeypatch, [[{**KEEP_PROXY, "n": 1}]], chunk=1)
    assert _derive(db, state, "--apply") == 0
    assert len(prov.prompts) == 1 and "pinned" not in prov.prompts[0]
    assert beliefs(db) == ["0.11.0", "127.0.0.1:3119"]
    assert json.loads(state.read_text())["watermark"] == 4


def test_the_watermark_stops_before_an_unread_turn_of_an_earlier_session(tmp_path, monkeypatch):
    """Excerpts go up session by session, so turn ids interleave across calls: session a holds
    turns 1 and 3, session b turn 2. With b's call failed, turn 3 is past the watermark and is
    left for the retry, or it would be written twice."""
    db = str(tmp_path / "m.db")
    texts = [
        ("a", 1, ENGINE),
        ("b", 1, PROXY),
        ("a", 2, "The retry limit is now set to 5 for the ingest worker."),
    ]
    with Store(db) as s:
        s.conn.executemany(
            "INSERT INTO turn(id,session,seq,ts,role,text,source,harness) "
            "VALUES (?,?,?,NULL,'user',?,?,'generic')",
            [(i, s_id, seq, text, f"{s_id}.jsonl") for i, (s_id, seq, text) in enumerate(texts, 1)],
        )
        s.conn.commit()
    retry = md.regions_from_texts([texts[2][2]])[0]
    keep_retry = _keep(2, retry, "ingest worker", "retry limit", "5")
    failing(monkeypatch, [[KEEP_ENGINE, keep_retry]], fail_on="deepseek", chunk=2)
    state = tmp_path / "state.json"
    assert _derive(db, state, "--apply") == md.EXIT_FAIL
    assert beliefs(db) == ["0.11.0"]
    assert json.loads(state.read_text())["watermark"] == 1
    stub(
        monkeypatch,
        [[{**KEEP_PROXY, "n": 1}, {**keep_retry, "n": 2}]],
        chunk=24,
    )
    assert _derive(db, state, "--apply") == 0
    assert beliefs(db) == ["0.11.0", "127.0.0.1:3119", "5"]
    assert json.loads(state.read_text())["watermark"] == 3


def test_a_failed_re_derive_never_moves_the_watermark_back(db, tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    md.save_state(state, {"watermark": 4, "runs": 1, "last_run": "2026-09-01T00:00:00Z"})
    failing(monkeypatch, [[KEEP_ENGINE]], fail_on="deepseek", chunk=1)
    assert _derive(db, state, "--apply", "--since", "0") == md.EXIT_FAIL
    saved = json.loads(state.read_text())
    assert saved["watermark"] == 4 and saved["runs"] == 1


def test_a_failed_re_derive_and_its_retry_open_a_review_once(tmp_path, monkeypatch, capsys):
    """Session a holds turns 1 and 3, session b turn 2, all read before. Re-read from 0, turn 3
    answers and turn 2 fails: the retry starts at 1 and reads turn 3 again."""
    db, state = str(tmp_path / "m.db"), tmp_path / "state.json"
    texts = [("a", 1, ENGINE), ("b", 1, PROXY), ("a", 2, "The proxy port is now set to 3119.")]
    with Store(db) as s:
        s.conn.executemany(
            "INSERT INTO turn(id,session,seq,ts,role,text,source,harness) "
            "VALUES (?,?,?,'2026-09-01T09:00:00Z','user',?,?,'generic')",
            [(i, s_id, seq, text, f"{s_id}.jsonl") for i, (s_id, seq, text) in enumerate(texts, 1)],
        )
        s.conn.commit()
        assert_belief(
            s, "proxy port", "set to", "4000", valid_from="2026-08-01T00:00:00Z", reliability=1.0
        )
    md.save_state(state, {"watermark": 3, "runs": 1, "last_run": "2026-09-01T00:00:00Z"})
    keep_port = _keep(2, texts[2][2], "proxy port", "set to", "3119")
    failing(monkeypatch, [[KEEP_ENGINE, keep_port]], fail_on="deepseek", chunk=2)
    assert _derive(db, state, "--apply", "--since", "0") == md.EXIT_FAIL
    assert "retry       : --since 1" in capsys.readouterr().out
    stub(monkeypatch, [[{**KEEP_PROXY, "n": 1}, keep_port]], chunk=2)
    assert _derive(db, state, "--apply", "--since", "1") == 0
    with Store(db) as s:
        assert s.conn.execute("SELECT count(*) FROM review").fetchone()[0] == 1
    assert json.loads(state.read_text())["watermark"] == 3


def test_an_excerpt_that_always_fails_holds_the_watermark_until_since_passes_it(
    db, tmp_path, monkeypatch, capsys
):
    """It is reported on every run and never skipped in silence; ``--since`` is the way past."""
    state = tmp_path / "state.json"
    failing(monkeypatch, [[KEEP_ENGINE]], fail_on="deepseek", chunk=1)
    assert _derive(db, state, "--apply") == md.EXIT_FAIL
    for _ in range(2):
        prov = failing(monkeypatch, [], fail_on="deepseek", chunk=1)
        assert _derive(db, state, "--apply") == md.EXIT_FAIL
        assert prov.usage.calls == 0  # nothing already read is paid for again
        assert json.loads(state.read_text())["watermark"] == 2
        assert "a model call failed twice" in capsys.readouterr().err
    assert beliefs(db) == ["0.11.0"]
    stub(monkeypatch, [], chunk=1)
    assert _derive(db, state, "--apply", "--since", "3") == 0
    saved = json.loads(state.read_text())
    assert saved["watermark"] == 4 and "last_failure" not in saved


def test_a_crash_between_the_beliefs_and_the_watermark_is_retried_without_doubles(
    db, tmp_path, monkeypatch
):
    state = tmp_path / "state.json"
    failing(monkeypatch, [[KEEP_ENGINE]], fail_on="deepseek", chunk=1)

    def full(path, data):
        raise OSError("No space left on device")

    with monkeypatch.context() as m:
        m.setattr(md, "save_state", full)
        assert _derive(db, state, "--apply") == md.EXIT_FAIL
    assert beliefs(db) == ["0.11.0"] and not state.exists()
    stub(monkeypatch, [[KEEP_ENGINE], [{**KEEP_PROXY, "n": 1}]], chunk=1)
    assert _derive(db, state, "--apply") == 0
    assert beliefs(db) == ["0.11.0", "127.0.0.1:3119"]
    assert json.loads(state.read_text())["watermark"] == 4


def test_a_dry_run_with_a_failed_chunk_exits_1_and_writes_nothing(db, tmp_path, monkeypatch):
    failing(monkeypatch, [[KEEP_ENGINE]], fail_on="deepseek", chunk=1)
    state = tmp_path / "state.json"
    assert _derive(db, state) == md.EXIT_FAIL
    assert not state.exists() and beliefs(db) == []


def test_if_stale_skips_a_recent_run_and_auto_needs_the_config(db, tmp_path, monkeypatch, capsys):
    state = tmp_path / "state.json"
    md.save_state(
        state,
        {"watermark": 0, "runs": 1, "last_run": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
    )
    prov = stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    assert main(["--db", db, "derive", "--state", str(state), "--if-stale", "24"]) == 0
    assert "skipped" in capsys.readouterr().out and prov.usage.calls == 0
    old = tmp_path / "old.json"
    md.save_state(old, {"watermark": 0, "runs": 1, "last_run": "2026-01-01T00:00:00Z"})
    # --auto without `derive.auto` on: silent no-op even though the run is stale
    assert (
        main(["--db", db, "derive", "--state", str(old), "--if-stale", "24", "--auto", "--quiet"])
        == 0
    )
    assert prov.usage.calls == 0
    assert main(["--db", db, "config", "derive.auto", "true"]) == 0
    assert (
        main(["--db", db, "derive", "--state", str(old), "--if-stale", "24", "--auto", "--quiet"])
        == 0
    )
    assert prov.usage.calls == 1


# ── providers ───────────────────────────────────────────────────────────
def test_openai_provider_needs_its_three_settings(db, tmp_path, monkeypatch, capsys):
    for k in md.ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    rc = main(["--db", db, "derive", "--provider", "openai"])
    assert rc == md.EXIT_CONFIG
    assert "OPENAI_API_KEY" in capsys.readouterr().err


def test_openai_rejected_credential_exits_4_after_one_call(db, tmp_path, monkeypatch, capsys):
    import urllib.error

    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("OPENAI_MODEL", "m")
    monkeypatch.setenv("OPENAI_API_KEY", "stale")
    calls = []

    def refuse(req, timeout=0):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(md.urllib.request, "urlopen", refuse)
    state = tmp_path / "state.json"
    rc = main(["--db", db, "derive", "--provider", "openai", "--state", str(state), "--apply"])
    assert rc == md.EXIT_UNAVAILABLE
    assert len(calls) == 1, "one call, not one per chunk with a retry each"
    assert "watermark not advanced" in capsys.readouterr().err
    assert_nothing_advanced(state)


def assert_nothing_advanced(state: Path) -> None:
    """A refused run records the attempt (for the backoff) and nothing else."""
    saved = json.loads(state.read_text())
    assert saved["watermark"] == 0 and saved["runs"] == 0 and saved["last_run"] is None
    assert saved["last_error"] == "ProviderUnavailable"


def fake_claude(
    tmp_path: Path, monkeypatch, body: str, help_text: str = "  --effort <level>"
) -> Path:
    """A `claude` on PATH that records its argv/env and prints a canned envelope. ``--help``
    prints ``help_text`` and is not logged: it is the provider's probe, not a spawn."""
    if sys.platform == "win32":
        pytest.skip("the fake claude is a POSIX shell script")
    log = tmp_path / "claude-calls.jsonl"
    script = tmp_path / "claude"
    script.write_text(
        "#!/bin/sh\n"
        f"[ \"$1\" = --help ] && {{ printf '%s\\n' '{help_text}'; exit 0; }}\n"
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        f"printf 'KEY=%s\\n' \"${{ANTHROPIC_API_KEY-unset}}\" >> '{log}'\n"
        f"printf 'THINK=%s\\n' \"${{MAX_THINKING_TOKENS-unset}}\" >> '{log}'\n"
        f"cat <<'EOF'\n{body}\nEOF\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-leak")
    return log


def test_claude_code_provider_runs_on_the_subscription(db, tmp_path, monkeypatch, capsys):
    envelope = json.dumps(
        {
            "type": "result",
            "is_error": False,
            "result": json.dumps([KEEP_ENGINE, KEEP_PROXY]),
            "usage": {"input_tokens": 900, "output_tokens": 60},
        }
    )
    log = fake_claude(tmp_path, monkeypatch, envelope)
    state = tmp_path / "state.json"
    assert main(["--db", db, "derive", "--state", str(state), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "haiku via claude -p (subscription)" in out and "created=2" in out
    calls = log.read_text()
    assert "--model haiku --output-format json --system-prompt" in calls
    assert "--tools  --no-session-persistence --exclude-dynamic-system-prompt-sections" in calls
    assert "--bare" not in calls, "--bare skips the subscription login"
    assert "KEY=unset" in calls, "the API key must not reach claude -p"
    assert "THINK=0" in calls, "thinking is switched off for the extraction"
    assert calls.count("KEY=") == 1, "both sessions' excerpts went in one spawn"


def effort_of(log: Path) -> list[str]:
    """The ``--effort`` value in each recorded spawn's argv, "" for a spawn without the flag.
    A spawn's argv spans lines (the excerpts do), so the log is split on the KEY= line that
    closes each record."""
    spawns = log.read_text().split("KEY=")[:-1]
    return [sp.split("--effort ")[1].split()[0] if "--effort " in sp else "" for sp in spawns]


def derive_once(db, tmp_path, *extra):
    return main(["--db", db, "derive", "--state", str(tmp_path / "s.json"), "--apply", *extra])


ENVELOPE = json.dumps({"type": "result", "is_error": False, "result": json.dumps([KEEP_ENGINE])})


def test_claude_code_spawn_pins_effort_low_by_default(db, tmp_path, monkeypatch):
    """Haiku 5.5 thinks adaptively and MAX_THINKING_TOKENS=0 no longer stops it (361/348/431/181
    output tokens for a ~100 token answer, 124/117/144/119 with --effort low), so the argv
    itself carries the level."""
    monkeypatch.delenv("MEMWARE_DERIVE_EFFORT", raising=False)
    log = fake_claude(tmp_path, monkeypatch, ENVELOPE)
    assert derive_once(db, tmp_path) == 0
    assert effort_of(log) == ["low"]
    assert "THINK=0" in log.read_text(), "the switch the older models obey stays"


@pytest.mark.parametrize("how", ["flag", "env", "config"])
def test_claude_code_effort_is_overridable_like_the_model(db, tmp_path, monkeypatch, how):
    monkeypatch.delenv("MEMWARE_DERIVE_EFFORT", raising=False)
    log = fake_claude(tmp_path, monkeypatch, ENVELOPE)
    extra: list[str] = []
    if how == "flag":
        extra = ["--effort", "medium"]
    elif how == "env":
        monkeypatch.setenv("MEMWARE_DERIVE_EFFORT", "medium")
    else:
        assert main(["config", "derive.effort", "medium"]) == 0
    assert derive_once(db, tmp_path, *extra) == 0
    assert effort_of(log) == ["medium"]


def test_effort_precedence_is_flag_then_config_then_env(db, tmp_path, monkeypatch):
    log = fake_claude(tmp_path, monkeypatch, ENVELOPE)
    monkeypatch.setenv("MEMWARE_DERIVE_EFFORT", "max")
    assert main(["config", "derive.effort", "medium"]) == 0
    assert derive_once(db, tmp_path) == 0
    assert derive_once(db, tmp_path, "--since", "0", "--effort", "high") == 0
    assert effort_of(log) == ["medium", "high"]


def test_effort_is_withheld_from_a_claude_that_does_not_list_it(db, tmp_path, monkeypatch):
    """An older `claude` fails a spawn on an unknown option, which would stop derive cold."""
    log = fake_claude(tmp_path, monkeypatch, ENVELOPE, help_text="  --model <model>")
    assert derive_once(db, tmp_path) == 0
    assert effort_of(log) == [""] and "--effort" not in log.read_text()


def test_an_unknown_effort_is_a_config_error_and_sends_nothing(db, tmp_path, monkeypatch, capsys):
    log = fake_claude(tmp_path, monkeypatch, ENVELOPE)
    monkeypatch.setenv("MEMWARE_DERIVE_EFFORT", "turbo")
    assert derive_once(db, tmp_path) == md.EXIT_CONFIG
    assert "turbo" in capsys.readouterr().err and not log.exists()


def test_claude_code_usage_limit_exits_4(db, tmp_path, monkeypatch, capsys):
    envelope = json.dumps(
        {"type": "result", "is_error": True, "result": "You've hit your session limit · resets 6pm"}
    )
    fake_claude(tmp_path, monkeypatch, envelope)
    state = tmp_path / "state.json"
    rc = main(["--db", db, "derive", "--state", str(state), "--apply"])
    assert rc == md.EXIT_UNAVAILABLE
    assert "usage limit" in capsys.readouterr().err
    assert_nothing_advanced(state)


def test_a_successful_reply_that_mentions_a_limit_is_not_a_usage_limit(
    db, tmp_path, monkeypatch, capsys
):
    """The model's own words about rate or usage limits are data, not a limit notice. Matching
    them aborted every run before the watermark moved (derive stalled from 2026-10-28)."""
    with Store(db) as s:
        s.conn.execute(
            "UPDATE turn SET text = 'The api rate limit is pinned at 40 requests per minute.' WHERE id = 1"
        )
        s.conn.commit()
    about_limits = {
        "n": 1,
        "anchor": "The api rate limit is pinned",
        "keep": True,
        "subject": "the api",
        "relation": "rate limit",
        "value": "40 requests per minute",
    }
    envelope = json.dumps(
        {"type": "result", "is_error": False, "result": json.dumps([about_limits])}
    )
    fake_claude(tmp_path, monkeypatch, envelope)
    state = tmp_path / "s.json"
    assert derive_once(db, tmp_path) == 0
    assert "claude reported a usage limit" not in capsys.readouterr().err
    assert state.exists(), "the watermark is saved"
    with Store(db) as s:
        assert [r["value"] for r in s.conn.execute("SELECT value FROM belief")] == [
            "40 requests per minute"
        ]


def test_a_backlog_past_the_session_cap_is_read_over_several_runs(tmp_path, monkeypatch):
    """The watermark went to the newest turn in the store even when the cap left sessions out,
    so a backlog lost every session past the cap. Each run now stops where the next begins, and
    a turn a session gained in between is read once, by the later run."""
    path = str(tmp_path / "backlog.db")
    rows = [(1, "a"), (2, "b"), (3, "c"), (4, "a"), (5, "d")]
    with Store(path) as s:
        s.conn.executemany(
            "INSERT INTO turn(id,session,seq,ts,role,text,source,harness) "
            "VALUES (?,?,?,'2026-09-01T00:00:00Z','user',?,'f.jsonl','claude-code')",
            [(i, sess, i, f"Service {i} is pinned at version {i}.0.") for i, sess in rows],
        )
        s.conn.commit()
    state = tmp_path / "s.json"
    argv = ["--db", path, "derive", "--state", str(state), "--apply", "--max-sessions", "2"]
    seen, marks = [], []
    for _ in range(3):
        prov = stub(monkeypatch, [[] for _ in range(9)], chunk=24)
        assert main(argv) == 0
        seen.append([i for i, _ in rows if any(f"Service {i} " in p for p in prov.prompts)])
        marks.append(json.loads(state.read_text())["watermark"])
    assert seen == [[1, 2], [3, 4], [5]]
    assert marks == [2, 4, 5]


def test_a_capped_rerun_from_the_start_never_moves_the_watermark_back(
    db, tmp_path, monkeypatch, capsys
):
    stub(monkeypatch, [[]], chunk=24)
    state = tmp_path / "s.json"
    md.save_state(state, {"watermark": 4, "runs": 1, "last_run": "2026-09-01T00:00:00Z"})
    assert derive_once(db, tmp_path, "--since", "0", "--max-sessions", "1") == 0
    out = capsys.readouterr().out
    assert json.loads(state.read_text())["watermark"] == 4
    assert "(capped); --since 2 reads on" in out and "stays at 4" in out


def test_missing_claude_binary_is_a_config_error(db, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))  # nothing on it
    rc = main(["--db", db, "derive"])
    assert rc == md.EXIT_CONFIG
    assert "claude" in capsys.readouterr().err


def test_env_file_supplies_openai_settings_and_process_env_wins(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text('OPENAI_BASE_URL="http://x/v1"\nOPENAI_MODEL=from-file\nOPENAI_API_KEY=k\n')
    for k in md.ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    env = md.read_env([f])
    assert env["OPENAI_BASE_URL"] == "http://x/v1" and env["OPENAI_MODEL"] == "from-file"
    monkeypatch.setenv("MEMWARE_DERIVE_MODEL", "from-env")
    assert md.OpenAIProvider(md.read_env([f])).model == "from-env"


# ── one derive at a time ────────────────────────────────────────────────
def test_a_live_lock_skips_and_a_stale_lock_is_taken_over(db, tmp_path, monkeypatch, capsys):
    """Two session-start hooks firing together must not derive the same turns twice."""
    prov = stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    state = tmp_path / "state.json"
    lock = tmp_path / "state.json.lock"
    lock.write_text(str(os.getpid()))  # a live holder
    assert main(["--db", db, "derive", "--state", str(state), "--apply"]) == 0
    assert "another derive is running" in capsys.readouterr().out
    assert prov.usage.calls == 0 and not state.exists()
    lock.write_text("999999999")  # a dead holder: taken over
    assert main(["--db", db, "derive", "--state", str(state), "--apply"]) == 0
    assert prov.usage.calls == 1 and state.exists() and not lock.exists()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="time.tzset is POSIX-only")
def test_last_run_age_is_utc_whatever_the_local_zone(monkeypatch):
    """A run that just finished is ~0 hours old. The old ``mktime - timezone`` arithmetic read
    an hour too old whenever the local zone was on daylight time — and on any given day one of
    these two zones is."""
    just_now = {"last_run": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        for tz in ("America/New_York", "Australia/Sydney"):
            with monkeypatch.context() as m:
                m.setenv("TZ", tz)
                time.tzset()
                age = md.last_run_age_hours(just_now)
                assert age is not None and abs(age) < 0.05, (tz, age)
    finally:
        time.tzset()


# ── --plan: what would leave the machine, without it leaving ───────────
ROOT = Path(__file__).resolve().parents[1]
ENGINE = "The engine is pinned at 0.11.0."
PROXY = "We switched to deepseek-v4-flash. The proxy lives at 127.0.0.1:3119."


def forbid_network(monkeypatch):
    """subprocess.run and urlopen both raise AND record: ``_call_chunk`` turns a chunk's
    exception into its own after a retry, so the record is what names the leak."""
    calls = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise AssertionError("--plan reached for the network")

    monkeypatch.setattr(md.subprocess, "run", refuse)
    monkeypatch.setattr(md.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(md.time, "sleep", lambda *_: None)
    return calls


def forbid_provider(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("--plan built a provider")

    monkeypatch.setattr(md, "make_provider", refuse)


def test_plan_prints_every_excerpt_without_claude_on_path(db, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))  # no `claude`
    for k in md.ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    state = tmp_path / "state.json"
    assert main(["--db", db, "derive", "--state", str(state), "--plan"]) == 0
    out = capsys.readouterr().out
    assert f"[1] {ENGINE}\n      session s-old  source memware:session/s-old/turn/1" in out
    assert f"[2] {PROXY}\n      session s-new  source memware:session/s-new/turn/3" in out
    assert "sessions    : 2 with new turns" in out
    assert f"excerpts    : 2  ({len(ENGINE) + len(PROXY)} chars)" in out
    assert "model calls : 1  (2 excerpts / chunk 24)" in out
    assert "destination : claude-code: haiku via claude -p (subscription)" in out
    assert "`claude` is not on PATH — a run would exit 2" in out
    assert not state.exists()


@pytest.mark.parametrize(
    "provider, where",
    [
        ("claude-code", "claude-code: haiku via claude -p (subscription)"),
        ("openai", "openai: small-model @ https://llm.example.com/v1"),
    ],
)
def test_plan_makes_no_provider_call(db, tmp_path, monkeypatch, capsys, provider, where):
    """Both providers are fully set up, so nothing but --plan stands between the excerpts and
    the network."""
    for k in md.ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    fake_claude(tmp_path, monkeypatch, json.dumps({"result": json.dumps([KEEP_ENGINE])}))
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("OPENAI_MODEL", "small-model")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    calls = forbid_network(monkeypatch)
    argv = ["--db", db, "derive", "--state", str(tmp_path / "s.json"), "--provider", provider]
    assert main([*argv, "--plan"]) == 0
    out = capsys.readouterr().out
    assert calls == [], "--plan called the provider"
    assert f"destination : {where}" in out and "not ready" not in out
    # the guard bites: the same command without --plan reaches for the network
    main(argv)
    assert calls


def test_plan_writes_no_state_and_ignores_the_run_lock(db, tmp_path, monkeypatch, capsys):
    forbid_provider(monkeypatch)
    state = tmp_path / "state.json"
    md.save_state(state, {"watermark": 2, "runs": 3, "last_run": "2026-09-01T00:00:00Z"})
    lock = tmp_path / "state.json.lock"
    lock.write_text(str(os.getpid()))  # a derive is running: a read-only view need not wait
    before = (state.read_bytes(), state.stat().st_mtime_ns, lock.read_bytes())
    assert main(["--db", db, "derive", "--state", str(state), "--plan"]) == 0
    out = capsys.readouterr().out
    assert (state.read_bytes(), state.stat().st_mtime_ns, lock.read_bytes()) == before
    assert "watermark   : 2 -> 4" in out and "s-old" not in out and "[1] We switched" in out
    assert "NOT advanced" in out
    lock.unlink()
    assert main(["--db", db, "derive", "--state", str(state), "--plan"]) == 0
    assert not lock.exists(), "--plan took the run lock"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("state")) == [
        "state.json"
    ]


def test_plan_honours_the_run_flags(db, tmp_path, monkeypatch, capsys):
    forbid_provider(monkeypatch)
    monkeypatch.setenv("PATH", str(tmp_path))
    for k in md.ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    base = ["--db", db, "derive", "--state", str(tmp_path / "state.json"), "--plan"]

    assert main([*base, "--since", "2"]) == 0
    out = capsys.readouterr().out
    assert "s-old" not in out and "sessions    : 1 with new turns\n" in out

    assert main([*base, "--max-sessions", "1"]) == 0
    out = capsys.readouterr().out
    assert "s-new" not in out and "sessions    : 1 with new turns (capped)" in out

    assert main([*base, "--since", "4"]) == 0
    out = capsys.readouterr().out
    assert "excerpts    : 0  (0 chars)" in out and "model calls : 0" in out

    assert main([*base, "--chunk", "1", "--model", "sonnet"]) == 0
    out = capsys.readouterr().out
    assert "model calls : 2  (2 excerpts / chunk 1)" in out
    assert "destination : claude-code: sonnet via claude -p (subscription)" in out

    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.com/v1/")
    assert main([*base, "--provider", "openai", "--model", "big-model"]) == 0
    out = capsys.readouterr().out
    assert "model calls : 1  (2 excerpts / chunk 8)" in out
    assert "destination : openai: big-model @ https://llm.example.com/v1\n" in out
    assert "not ready   : OPENAI_API_KEY not set — a run would exit 2" in out

    assert main([*base, "--quiet"]) == 0
    labels = [ln.split(" : ")[0].strip() for ln in capsys.readouterr().out.splitlines()]
    assert labels == [
        "sources",
        "turns",
        "sessions",
        "excerpts",
        "model calls",
        "destination",
        "not ready",
    ]


def test_plan_lists_exactly_what_a_run_sends(db, monkeypatch, capsys):
    prov = stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    assert main(["--db", db, "derive"]) == 0
    capsys.readouterr()
    assert main(["--db", db, "derive", "--plan"]) == 0
    listed = [ln.strip() for ln in capsys.readouterr().out.splitlines() if ln.startswith("  [")]
    assert "\n\n".join(listed) == prov.prompts[0]


def test_plan_and_apply_are_exclusive_and_chunk_is_positive(db, capsys):
    for argv in (["--plan", "--apply"], ["--plan", "--chunk", "0"], ["--plan", "--chunk", "x"]):
        with pytest.raises(SystemExit) as e:
            main(["--db", db, "derive", *argv])
        assert e.value.code == 2
    err = capsys.readouterr().err
    assert "not allowed with argument" in err and "must be at least 1" in err
    assert "expected a whole number" in err


def test_plan_refuses_an_unknown_provider_like_a_run(db, monkeypatch, capsys):
    """No destination to describe: the plan fails the way the run would, exit 2."""
    monkeypatch.setenv("MEMWARE_DERIVE_PROVIDER", "carrier-pigeon")
    assert main(["--db", db, "derive", "--plan"]) == md.EXIT_CONFIG
    assert "unknown provider 'carrier-pigeon'" in capsys.readouterr().err


def test_a_dry_run_still_sends_the_excerpts_to_the_provider(db, tmp_path, monkeypatch, capsys):
    """Pinned so the docs and the code cannot drift apart again: a dry run skips the write and
    the watermark, not the model call."""
    envelope = json.dumps(
        {"type": "result", "is_error": False, "result": json.dumps([KEEP_ENGINE, KEEP_PROXY])}
    )
    log = fake_claude(tmp_path, monkeypatch, envelope)
    state = tmp_path / "state.json"
    assert main(["--db", db, "derive", "--state", str(state)]) == 0
    sent = log.read_text()
    assert ENGINE in sent and PROXY in sent
    assert "dry run (excerpts go to the model, no writes)" in capsys.readouterr().out
    assert not state.exists()
    with Store(db) as s:
        assert s.conn.execute("SELECT count(*) FROM belief").fetchone()[0] == 0


def test_the_docs_say_a_dry_run_sends_and_point_at_plan(capsys):
    with pytest.raises(SystemExit):
        main(["derive", "--help"])
    texts = {
        "--help": capsys.readouterr().out,
        "README.md": (ROOT / "README.md").read_text(),
        "docs/scheduling.md": (ROOT / "docs" / "scheduling.md").read_text(),
    }
    for name, text in texts.items():
        flat = " ".join(text.split())
        assert "--plan" in flat, name
        mentions = list(re.finditer(r"dry run", flat, re.I))
        assert mentions, name
        for m in mentions:
            assert "send" in flat[m.end() : m.end() + 40], (
                f"{name}: {flat[m.start() : m.end() + 60]!r}"
            )


# ── issue #38: a measurement is a snapshot, and a short setting is still a fact ──
ISSUE_38 = [
    "The dedup fix is now validated. We removed 10,671 duplicate rows across 2,223 accounts in "
    "the staging table. The join key is account_id.",
    "Backfill is now complete. The staging table holds 4.2 million rows today and 83% of them "
    "carry a non-null region code.",
    "The retry limit is now set to 5 for the ingest worker. That value lives in config/worker.yaml.",
]


def _keep(n: int, region: str, subject: str, relation: str, value: str) -> dict:
    return {
        "n": n,
        "anchor": " ".join(region.split()[:6]),
        "keep": True,
        "subject": subject,
        "relation": relation,
        "value": value,
    }


def test_issue_38_the_gate_rejects_the_measurements_and_admits_the_retry_limit(
    tmp_path, monkeypatch, capsys
):
    """The #38 corpus, with a fake provider that keeps every excerpt, as a weak model does: the
    deterministic gate alone decides. The row count and the dedup total are measurements, and
    "5" for a retry limit is a setting, not a fragment too short to be a value."""
    db = str(tmp_path / "m.db")
    with Store(db) as s:
        s.conn.executemany(
            "INSERT INTO turn(session,seq,ts,role,text,source,harness) VALUES (?,?,?,?,?,?,?)",
            [
                ("t", i, None, "assistant", text, "t.jsonl", "generic")
                for i, text in enumerate(ISSUE_38)
            ],
        )
        s.conn.commit()
    regions = [md.regions_from_texts([text])[0] for text in ISSUE_38]
    stub(
        monkeypatch,
        [
            [
                _keep(1, regions[0], "staging table", "duplicate rows removed", "10,671"),
                _keep(2, regions[1], "staging table", "row count", "4.2 million rows"),
                _keep(3, regions[2], "ingest worker", "retry limit", "5"),
            ]
        ],
        chunk=24,
    )
    assert main(["--db", db, "derive", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "created=1" in out
    assert "measurement=2" in out and "value too short" not in out
    with Store(db) as s:
        rows = s.conn.execute("SELECT subject, relation, value FROM belief").fetchall()
    assert [tuple(r) for r in rows] == [("ingest worker", "retry limit", "5")]


@pytest.mark.parametrize(
    "subject, relation, value, reason",
    [
        ("the table", "row count", "4.2 million rows", "vague subject"),
        ("repo", "license", "MIT", "vague subject"),
        ("the worker", "retry limit", "5", "vague subject"),
        ("staging table", "row count", "4.2 million rows", "measurement"),
        ("staging table", "null rate", "83%", "measurement"),
        ("memware test suite", "test count", "91 tests", "measurement"),
        ("staging table", "rows backfilled", "3 of 5", "measurement"),
        ("memware main branch", "current version", "0.4.0", "moving version"),
        ("built memware wheel", "version", "0.5.0", "moving version"),
        ("memware PR #12", "state", "merged", "status"),
        ("memware ci", "status", "failing", "status"),
        ("card t_cd03d14d", "status", "review", "status"),
        ("backfill", "progress", "83%", "measurement"),
        ("graph_health scan", "status", "clean 0 for three weeks", "status"),
        ("ingest worker", "retry limit", "x", "value too short"),
        ("ingest queue", "row count", "12,000", "measurement"),
        ("memware PR #31", "must-fix issue", "retract skips confirmed rows", "status"),
        ("memware", "known issue", "the digest header repeats on resume", "status"),
        ("memware PR #31", "ci status", "green", "status"),
        ("scheduled_export", "null rate", "41% null", "measurement"),
    ],
)
def test_the_gate_refuses_a_snapshot_or_a_thing_with_no_name(subject, relation, value, reason):
    region = f"Noted: {subject} {relation} is now {value} for good."
    cand, why = md.validate(_keep(1, region, subject, relation, value), region)
    assert cand is None and why.startswith(reason), why


@pytest.mark.parametrize(
    "subject, relation, value",
    [
        ("ingest worker", "retry limit", "5"),  # a setting: short and numeric is still a fact
        ("ingest worker", "batch size", "500"),  # "size", but a setting beside it
        ("ruff", "pinned version", "0.16.5"),  # pinned, not moving
        ("staging api", "port", "8443"),
        ("the staging table", "join key", "account_id"),  # named, not generic
        ("memware repo", "license", "MIT"),
        # the review's config cases (a generic "model" subject is refused as vague, separately)
        ("ruff", "line length", "100"),
        ("db connection pool", "size", "20"),
        ("api", "page size", "50"),
        ("sentry", "sample rate", "0.1"),
        ("gunicorn", "worker count", "4"),  # one character, and a setting
        ("k8s pod", "memory request", "512Mi"),
        ("claude model", "context length", "200000 tokens"),
        ("sidebar", "default state", "open"),
        ("circuit breaker", "initial state", "closed"),
        # the second review's cases: a qualifier, or nothing unambiguous, is durable
        ("api", "p99 latency slo", "200ms"),
        ("checkout service SLA", "uptime commitment", "99.9%"),
        ("pytest-cov", "fail under coverage", "90%"),
        ("nightly backup cron", "runs every", "6 hours"),
        ("memware digest", "sessions listed", "5"),
        ("ci", "status check", "required"),
        ("order state machine", "final state", "completed"),
        ("deploy pipeline", "stage", "production"),
        ("main branch", "python version", "3.12"),
        ("feature flag dark_mode", "state", "enabled"),
        ("rollout", "percentage", "10%"),
        ("digware PR #82", "merged date", "2026-07-25"),
    ],
)
def test_the_gate_admits_a_durable_fact(subject, relation, value):
    region = f"Noted: {subject} {relation} is now {value} for good."
    cand, why = md.validate(_keep(1, region, subject, relation, value), region)
    assert why is None and cand == {"subject": subject, "relation": relation, "value": value}


def test_the_prompt_rejects_measurements_and_transient_state_and_tests_a_vague_subject():
    for phrase in (
        "a measurement",
        "4.2 million rows",
        "the version a branch, build or install is currently at",
        "the status of an issue, PR,",
        "what a PR contains",
        "would the value need re-checking to know it is still true?",
        "a defect, a review finding or an open issue: it stops being true when someone fixes it",
        "A fix, its cause, a workaround, or a by-design limitation would not",
        '("the table", "the repo", "the worker"',
    ):
        assert phrase in " ".join(md.SYSTEM.split()), phrase


def test_derive_and_the_injection_gate_agree_on_what_derive_writes():
    from memware.volatile import DERIVED_RELIABILITY, DERIVED_SOURCE, human_stated

    assert md.RELIABILITY == DERIVED_RELIABILITY
    assert md.source_pointer("s", 1).startswith(DERIVED_SOURCE)
    assert not human_stated(md.RELIABILITY, md.source_pointer("s", 1))


# ── the self-restart loop ───────────────────────────────────────────────
# derive's `claude -p` child loads the user's plugins, memware's among them. Its SessionStart
# hook runs `memware derive --apply --auto --if-stale 24` in the background, and its prompt hook
# runs `memware context --from-hook`. A run refused on a usage limit saved no state, so the
# child's own derive found the store still stale once the parent released the lock, spawned
# another child, and so on: one spawn every few seconds until a run got through, each prompt
# also sent to the relevance filter's endpoint when that was on.
LIMIT_ENVELOPE = json.dumps(
    {"type": "result", "is_error": True, "result": "You've hit your session limit · resets 6pm"}
)
HOOK_DERIVE = ["derive", "--apply", "--auto", "--if-stale", "24", "--quiet"]


def plugin_claude(tmp_path: Path, monkeypatch, body: str) -> tuple[Path, Path]:
    """A `claude` that behaves like Claude Code with the memware plugin loaded: every spawn
    queues the SessionStart hook's derive, with the environment the hook would see, then prints
    ``body``. The test plays the queue back once the spawning run has returned and released its
    lock, which is when the real hook's backgrounded derive gets the lock."""
    if sys.platform == "win32":
        pytest.skip("the fake claude is a POSIX shell script")
    spawns, queue = tmp_path / "spawns.log", tmp_path / "hook-queue.log"
    script = tmp_path / "claude"
    script.write_text(
        "#!/bin/sh\n"
        "[ \"$1\" = --help ] && { printf '%s\\n' '  --effort <level>'; exit 0; }\n"
        f"echo spawn >> '{spawns}'\n"
        "printf 'HOOKS_OFF=%s NO_CAPTURE=%s\\n' "
        f'"${{MEMWARE_HOOKS_OFF-}}" "${{MEMWARE_NO_CAPTURE-}}" >> \'{queue}\'\n'
        f"cat <<'EOF'\n{body}\nEOF\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return spawns, queue


CHILD_ENV = (("MEMWARE_HOOKS_OFF", "HOOKS_OFF"), ("MEMWARE_NO_CAPTURE", "NO_CAPTURE"))


def play_hook_queue(db: str, state: Path, queue: Path, monkeypatch, rounds: int = 6) -> None:
    """Run each queued SessionStart derive in the environment its child would hand it, as the
    backgrounded hook would after the parent exits, for at most ``rounds`` links of the chain."""
    played = 0
    for _ in range(rounds):
        lines = queue.read_text().splitlines() if queue.exists() else []
        if played >= len(lines):
            return
        for line in lines[played:]:
            seen = dict(kv.split("=", 1) for kv in line.split())
            with monkeypatch.context() as m:
                for var, key in CHILD_ENV:
                    if seen.get(key):
                        m.setenv(var, seen[key])
                    else:
                        m.delenv(var, raising=False)
                main(["--db", db, *HOOK_DERIVE, "--state", str(state)])
        played = len(lines)


def test_a_refused_run_does_not_restart_itself_through_its_own_child(db, tmp_path, monkeypatch):
    spawns, queue = plugin_claude(tmp_path, monkeypatch, LIMIT_ENVELOPE)
    assert main(["--db", db, "config", "derive.auto", "true"]) == 0
    state = tmp_path / "state.json"
    rc = main(["--db", db, *HOOK_DERIVE, "--state", str(state)])
    assert rc == md.EXIT_UNAVAILABLE
    play_hook_queue(db, state, queue, monkeypatch)
    assert spawns.read_text().count("spawn") == 1, "the child's own hook started another derive"


def test_the_claude_child_runs_with_memware_hooks_off_and_capture_off(db, tmp_path, monkeypatch):
    _, queue = plugin_claude(tmp_path, monkeypatch, ENVELOPE)
    assert derive_once(db, tmp_path) == 0
    assert queue.read_text().split() == ["HOOKS_OFF=1", "NO_CAPTURE=1"]


@pytest.mark.parametrize(
    "argv",
    [
        HOOK_DERIVE,
        ["derive", "--apply", "--if-stale", "24"],
        ["sync", "--harness", "claude-code"],
        ["sync", "--harness", "claude-code", "--from-hook"],
        ["backup", "--if-stale", "20", "--quiet"],
        ["context", "--from-hook"],
        ["digest", "--from-hook"],
        ["notice", "--from-hook"],
    ],
)
def test_every_hook_command_is_inert_in_a_child_memware_spawned(
    db, tmp_path, monkeypatch, capsys, argv
):
    """The plugin's hook commands, as hooks.json runs them, do nothing in derive's child: no
    run, no sync, no snapshot, no injected context and no relevance-filter call."""
    from memware import relevance

    def boom(*_a, **_k):
        raise AssertionError("a hook in memware's own child got past the switch")

    # Switched on and with somewhere to write, so only the switch keeps these two quiet.
    snapshots = tmp_path / "snapshots"
    assert main(["config", "derive.auto", "true"]) == 0
    assert main(["config", "backup.dest", str(snapshots)]) == 0
    capsys.readouterr()
    monkeypatch.setattr(relevance, "_judge", boom)
    monkeypatch.setattr(md, "make_provider", boom)
    monkeypatch.setenv("MEMWARE_HOOKS_OFF", "1")
    monkeypatch.setenv("MEMWARE_NO_CAPTURE", "1")
    payload = {
        "prompt": "the engine is pinned",
        "transcript_path": str(tmp_path / "t.jsonl"),
        "cwd": str(tmp_path),
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert main(["--db", db, *argv]) == 0
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "memware-home" / "no-capture.txt").exists()
    assert not snapshots.exists() or not any(snapshots.iterdir())


def test_hooks_off_leaves_a_command_a_person_typed_alone(db, tmp_path, monkeypatch):
    """The switch silences the hook-shaped invocations only; a plain run still runs."""
    prov = stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    monkeypatch.setenv("MEMWARE_HOOKS_OFF", "1")
    assert main(["--db", db, "derive", "--state", str(tmp_path / "s.json"), "--apply"]) == 0
    assert prov.usage.calls == 1


def _ago(hours: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours * 3600))


def _derive(db: str, state: Path, *flags: str) -> int:
    return main(["--db", db, "derive", "--state", str(state), *flags])


def test_a_refused_run_records_the_attempt_and_advances_nothing(db, tmp_path, monkeypatch):
    fake_claude(tmp_path, monkeypatch, LIMIT_ENVELOPE)
    state = tmp_path / "state.json"
    assert _derive(db, state, "--apply") == md.EXIT_UNAVAILABLE
    assert_nothing_advanced(state)
    age = md.age_hours(json.loads(state.read_text())["last_failure"])
    assert age is not None and age < 0.1


def test_a_dry_run_failure_writes_no_state(db, tmp_path, monkeypatch):
    fake_claude(tmp_path, monkeypatch, LIMIT_ENVELOPE)
    state = tmp_path / "state.json"
    assert _derive(db, state) == md.EXIT_UNAVAILABLE
    assert not state.exists()


def test_a_config_error_is_not_backed_off(db, tmp_path, monkeypatch):
    """Refused before any call, so it costs nothing to repeat and the backoff would only hide
    the exit-2 'not configured' from the next session start."""
    monkeypatch.setenv("PATH", str(tmp_path))  # no claude
    state = tmp_path / "state.json"
    assert _derive(db, state, "--apply") == md.EXIT_CONFIG
    assert not state.exists()


FAILED = {
    "watermark": 0,
    "runs": 3,
    "last_run": "2026-01-01T00:00:00Z",
    "last_error": "ProviderUnavailable",
}


def test_a_scheduled_run_backs_off_after_a_failure_and_a_manual_run_does_not(
    db, tmp_path, monkeypatch, capsys
):
    assert main(["--db", db, "config", "derive.auto", "true"]) == 0
    state = tmp_path / "state.json"
    md.save_state(state, {**FAILED, "last_failure": _ago(0.2)})
    prov = stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY], [KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    assert _derive(db, state, "--apply", "--auto", "--if-stale", "24") == 0
    assert "skipped: the last attempt failed" in capsys.readouterr().out
    assert prov.usage.calls == 0
    # a person asking for a run gets one, backoff or not
    assert _derive(db, state, "--apply", "--quiet") == 0
    assert prov.usage.calls == 1
    saved = json.loads(state.read_text())
    assert "last_failure" not in saved and "last_error" not in saved, "a success clears it"
    # past the backoff, the schedule retries
    md.save_state(state, {**FAILED, "last_failure": _ago(md.FAILED_RUN_BACKOFF_HOURS + 0.1)})
    flags = ("--apply", "--auto", "--if-stale", "24", "--since", "0", "--quiet")
    assert _derive(db, state, *flags) == 0
    assert prov.usage.calls == 2


def test_the_backoff_never_outlasts_the_schedule_that_asked(db, tmp_path, monkeypatch):
    """--if-stale 0.1 is a caller who wants a run every six minutes; a failure backs it off for
    at most that long, not the default hour."""
    state = tmp_path / "state.json"
    md.save_state(state, {**FAILED, "last_run": None, "last_failure": _ago(0.2)})
    prov = stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    assert _derive(db, state, "--apply", "--if-stale", "0.1", "--quiet") == 0
    assert prov.usage.calls == 1


def test_an_old_state_file_without_the_failure_fields_still_reads(db, tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"watermark": 0, "runs": 2, "last_run": "2026-01-01T00:00:00Z"}))
    prov = stub(monkeypatch, [[KEEP_ENGINE, KEEP_PROXY]], chunk=24)
    assert _derive(db, state, "--apply", "--if-stale", "24", "--quiet") == 0
    assert prov.usage.calls == 1


def test_stats_reports_the_last_failed_attempt(db):
    md.save_state(md.state_path(db), {**FAILED, "last_failure": _ago(0.5)})
    conn = md.open_readonly(db)
    try:
        d = md.status(conn, db)
    finally:
        conn.close()
    assert d["last_error"] == "ProviderUnavailable" and d["last_failure_age_hours"] == 0.5
