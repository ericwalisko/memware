"""Which belief lines the prompt hook has already put in this session's context.

Claude Code writes each prompt hook's output into the session transcript, as an ``attachment``
record of type ``hook_additional_context``, and keeps it in the conversation from then on. A line
printed again tells the model nothing new. The transcript is the only state read here, so nothing
is stored and a new session starts empty.

A compaction replaces the conversation with a summary, so what was printed before the last one is
no longer in context and may be printed again. Lines are compared as printed: a belief with a new
value or date is a different line.

Anything unreadable counts as not shown, so the worst case is a repeated line. The exception is a
conversation rewound to before a line was printed: the transcript still holds the abandoned
branch, so the line stays out until the next compaction. ``recall`` still finds it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from memware.digest import CONTEXT_TITLE

MAX_BYTES = 32 * 1024 * 1024
"""How much of the end of a transcript is read. The hook runs before every prompt, and a long
session's transcript can reach hundreds of megabytes."""

_TITLE = CONTEXT_TITLE.encode()
_BOUNDARY = b"compact_boundary"


def shown_lines(transcript: str | None, *, max_bytes: int = MAX_BYTES) -> set[str]:
    """The lines of every prompt-hook block in ``transcript`` since its last compaction."""
    if not transcript:
        return set()
    path = Path(transcript).expanduser()
    try:
        if not path.is_file():
            return set()
        with path.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - max_bytes))
            tail = f.read(max_bytes)
    except OSError:
        return set()
    shown: set[str] = set()
    for raw in tail.split(b"\n"):
        if _TITLE not in raw and _BOUNDARY not in raw:
            continue
        try:
            record = json.loads(raw)
        except ValueError:  # the line the read started inside, or one still being written
            continue
        if not isinstance(record, dict) or record.get("isSidechain"):
            continue
        if record.get("type") == "system" and record.get("subtype") == "compact_boundary":
            shown.clear()
        else:
            shown.update(_block_lines(record.get("attachment")))
    return shown


def _block_lines(attachment: object) -> list[str]:
    """The belief lines of memware's block in one attachment record; [] for any other record."""
    if (
        not isinstance(attachment, dict)
        or attachment.get("type") != "hook_additional_context"
        or attachment.get("hookEvent") != "UserPromptSubmit"
    ):
        return []
    content = attachment.get("content")
    texts = content if isinstance(content, list) else [content]
    return [
        line
        for text in texts
        if isinstance(text, str) and text.startswith(CONTEXT_TITLE)
        for line in text.split("\n")[1:]
    ]
