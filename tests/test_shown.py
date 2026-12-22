"""The prompt hook prints a belief once per context: a line it already printed in this session
stays out until a compaction drops it (memware.shown). Transcripts here are synthetic, in the
record shape Claude Code writes."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from memware.cli import main
from memware.digest import CONTEXT_TITLE
from memware.ledger import assert_belief
from memware.shown import shown_lines
from memware.store import Store

PROMPT = "is the widget service ready?"
WHEN = "2026-09-01T00:00:00Z"
OWNER = "- widget service owner: the platform team (recorded 2026-09-01)"
PORT = "- widget service port: 8080 (recorded 2026-09-01)"
BOUNDARY = {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"}


def block(*lines: str, **over: object) -> dict[str, object]:
    """The transcript record of one prompt-hook output."""
    attachment = {
        "type": "hook_additional_context",
        "hookEvent": "UserPromptSubmit",
        "hookName": "UserPromptSubmit",
        "content": ["\n".join([CONTEXT_TITLE, *lines])],
    }
    attachment.update(over)
    return {"type": "attachment", "attachment": attachment}


def write(path: Path, *records: object) -> str:
    # Claude Code ends lines with \n on every platform; text mode would write \r\n on Windows.
    path.write_bytes("".join(json.dumps(r) + "\n" for r in records).encode())
    return str(path)


@pytest.fixture()
def db(tmp_path: Path) -> str:
    path = str(tmp_path / "m.db")
    with Store(path) as s:
        assert_belief(s, "widget service", "owner", "the platform team", valid_from=WHEN)
        assert_belief(s, "widget service", "port", "8080", valid_from=WHEN)
    return path


@pytest.fixture()
def hook(db, capsys, monkeypatch):
    def run(transcript: str | None = None, *args: str) -> set[str]:
        payload = {"hook_event_name": "UserPromptSubmit", "prompt": PROMPT, "session_id": "s-1"}
        if transcript is not None:
            payload["transcript_path"] = transcript
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        assert main(["--db", db, "context", "--from-hook", *args]) == 0
        out = capsys.readouterr().out
        if not out:
            return set()
        text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        return set(text.split("\n")[1:])

    return run


def test_a_line_already_in_context_is_not_printed_again(hook, tmp_path):
    t = tmp_path / "s.jsonl"
    assert hook(write(t)) == {OWNER, PORT}
    assert hook(write(t, block(OWNER))) == {PORT}


def test_nothing_new_prints_nothing(hook, tmp_path):
    assert hook(write(tmp_path / "s.jsonl", block(OWNER), block(PORT))) == set()


def test_a_compaction_lets_a_line_be_printed_again(hook, tmp_path):
    t = tmp_path / "s.jsonl"
    assert hook(write(t, block(OWNER, PORT), BOUNDARY)) == {OWNER, PORT}
    assert hook(write(t, block(OWNER, PORT), BOUNDARY, block(PORT))) == {OWNER}


def test_a_new_value_is_a_new_line(hook, db, tmp_path):
    with Store(db) as s:
        assert_belief(s, "widget service", "port", "9090", valid_from="2026-09-02T00:00:00Z")
    new = "- widget service port: 9090 (recorded 2026-09-02)"
    assert hook(write(tmp_path / "s.jsonl", block(OWNER, PORT))) == {new}


def test_a_repeat_does_not_make_room_for_a_lower_ranked_belief(hook, tmp_path):
    (first,) = hook(None, "-k", "1")
    assert hook(write(tmp_path / "s.jsonl", block(first)), "-k", "1") == set()


def test_the_plain_command_repeats_itself(db, capsys):
    for _ in range(2):
        assert main(["--db", db, "context", PROMPT]) == 0
        assert set(capsys.readouterr().out.strip().split("\n")[1:]) == {OWNER, PORT}


@pytest.mark.parametrize(
    "record",
    [
        block(OWNER, hookEvent="SessionStart"),  # the digest's event, not the prompt hook's
        block(OWNER, type="hook_success"),
        block(OWNER, content=[f"another plugin quotes it\n{CONTEXT_TITLE}\n{OWNER}"]),
        block(OWNER, content=None),
        {**block(OWNER), "isSidechain": True},  # a subagent's context is not this one
        {"type": "user", "message": {"role": "user", "content": f"{CONTEXT_TITLE}\n{OWNER}"}},
        {"type": "attachment", "attachment": f"{CONTEXT_TITLE}\n{OWNER}"},
        [CONTEXT_TITLE, OWNER],
    ],
)
def test_only_the_prompt_hooks_own_blocks_count(tmp_path, record):
    assert shown_lines(write(tmp_path / "s.jsonl", record)) == set()


def test_a_quoted_boundary_is_not_a_compaction(tmp_path):
    quoted = {"type": "user", "message": {"role": "user", "content": json.dumps(BOUNDARY)}}
    assert shown_lines(write(tmp_path / "s.jsonl", block(OWNER), quoted)) == {OWNER}


def test_content_as_one_string_is_read(tmp_path):
    record = block(content=f"{CONTEXT_TITLE}\n{OWNER}")
    assert shown_lines(write(tmp_path / "s.jsonl", record)) == {OWNER}


def test_an_unreadable_transcript_counts_as_nothing_shown(hook, tmp_path, monkeypatch):
    assert shown_lines(None) == set()
    assert hook(str(tmp_path / "missing.jsonl")) == {OWNER, PORT}
    assert hook(str(tmp_path)) == {OWNER, PORT}  # a directory
    t = tmp_path / "s.jsonl"
    write(t, block(OWNER))
    with t.open("a", encoding="utf-8") as f:
        f.write(json.dumps(block(PORT))[:-5])  # still being written
    assert shown_lines(str(t)) == {OWNER}

    def refuse(*a: object, **k: object) -> None:
        raise PermissionError

    monkeypatch.setattr(Path, "open", refuse)
    assert shown_lines(str(t)) == set()


def test_only_the_end_of_a_long_transcript_is_read(tmp_path):
    t = write(tmp_path / "s.jsonl", block(OWNER), {"type": "user", "pad": "x" * 500}, block(PORT))
    last = len(json.dumps(block(PORT))) + 1
    assert shown_lines(t, max_bytes=last) == {PORT}
    assert shown_lines(t, max_bytes=last + 100) == {PORT}  # starts inside the padding
    assert shown_lines(t) == {OWNER, PORT}
