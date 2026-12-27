"""``memware derive`` — fill the belief ledger from the transcripts, on a schedule you don't need.

The ledger has two writers. An agent asserts a belief when it notices one (the ``remember``
tool, ``memware assert``). This is the other: a pass over every turn indexed since the last
pass that finds durable facts and files them as ``(subject, relation, value)`` triples, each
with a source pointer into the transcript and the turn's own event time as ``valid_from``.

Two halves, and the deterministic one decides:

* **regex for recall, model for precision.** A trigger regex finds sentences that look like
  a fact ("is now", "switched to", "pinned", "defaults to" …) and hands the model each one
  with its neighbours. The model turns a region into a triple or rejects it.
* **a deterministic backstop after the model.** ``validate()`` admits a triple only if every
  content word of its value occurs in the excerpt (GROUNDEDNESS), the model echoed the right
  excerpt back (``anchor``), and the shape is a fact rather than an order, a pronoun, a generic
  noun with no name, or a snapshot: a measurement, a moving version or a status
  (:func:`memware.volatile.classify`, which the prompt hook applies to older stores too). A
  model cannot introduce a fact the evidence does not contain; a bad model writes less, not
  wrong. Writes carry reliability 0.5 under ``gate_conflicts``, below any human-stated belief,
  so a challenge to one lands in ``memware review``, never in the ledger.

Providers: ``claude-code`` (default) runs the extraction through the Claude Code CLI on your
own subscription — no key, no endpoint, nothing to configure if ``claude`` is on your PATH.
``openai`` is any OpenAI-compatible chat endpoint via ``OPENAI_BASE_URL`` / ``OPENAI_MODEL`` /
``OPENAI_API_KEY`` (environment, or ``<memware home>/.env``). There is no fallback chain: a
model that was not chosen does not get to write into a ledger a human is expected to trust.

It reads interactive sessions only unless ``derive.sources`` is ``all``. The Claude Code parser
records each turn's ``entrypoint``, and a turn from ``claude -p`` or an Agent SDK run
(:data:`HEADLESS_ENTRYPOINTS`) is passed over: those runs are most of the transcripts on a
machine that runs agent lanes, and some are eval scaffolding whose prompts read like facts. A
lane whose sessions hold real decisions opts back in with ``memware config derive.sources all``.
A turn with no entrypoint is read as interactive. The watermark still advances past a skipped
turn, so switching the setting later changes what the next run reads, not what earlier runs read
(``--since`` re-reads older turns).

The watermark (the highest turn id considered) lives beside the database in
``<db>.derive.json``, so a scratch database keeps its own state and can never advance the
live one. Runs are incremental and idempotent, which is what makes ``--if-stale`` safe to call
from a session hook: run it whenever the machine is on, it does the right amount of work. A
failed ``--apply`` run leaves ``last_run`` and the run count alone but records
``last_failure``, and a throttled run (``--if-stale``) waits :data:`FAILED_RUN_BACKOFF_HOURS`
after one rather than retrying at every session start. It leaves the watermark alone too,
except when a model call fails twice part way through: the excerpts answered before it are
written and the watermark stops before the first turn left unread. The ``claude -p`` the default
provider spawns runs with ``MEMWARE_HOOKS_OFF`` and ``MEMWARE_NO_CAPTURE``, so memware's own hooks in
that child start nothing (:data:`memware.ingest.HOOKS_OFF_ENV`).

Without ``--apply`` a run is a dry run, and a dry run is not offline: it sends every excerpt to
the provider and skips only the ledger write and the watermark. ``--plan`` is the view that
sends nothing — the same excerpts, each with its source pointer, the number of model calls and
the destination, printed before any provider exists. It is what to read before switching
``derive`` on for transcripts that must not leave the machine.

Exit codes: 0 done (or nothing to do); 1 a model call failed twice (:class:`ExtractionIncomplete`)
or an unexpected failure; 2 not configured (no provider credential, no ``claude`` on PATH);
4 provider unavailable right now (rejected credential, usage limit) — nothing written,
watermark untouched, try again later.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from memware import __version__
from memware.config import get_dotted, load_config, memware_home
from memware.fsperm import private_dir
from memware.ingest import HOOKS_OFF_ENV, NO_CAPTURE_ENV
from memware.instruction import instruction_shaped
from memware.ledger import Policy, assert_belief
from memware.store import Store, age_hours
from memware.volatile import DESCRIBE, classify, label, names_setting, wordset

RELIABILITY = 0.5  # a machine read a transcript: below every human-stated belief
POLICY = Policy.GATE_CONFLICTS

MAX_SESSIONS = 60  # per run; a backlog drains over several runs
MAX_REGIONS_PER_SESSION = 24
MAX_CANDIDATES_PER_SESSION = 8
MAX_REGION_CHARS = 1200  # a runaway "sentence" is a code block, not prose
MAX_TURNS_PER_SESSION = 120

MAX_SUBJECT_CHARS = 80
MAX_RELATION_WORDS = 4
MAX_VALUE_CHARS = 200

EXIT_OK, EXIT_FAIL, EXIT_CONFIG, EXIT_UNAVAILABLE = 0, 1, 2, 4


class ProviderConfigError(RuntimeError):
    """Nothing to call: no credential, no endpoint, or no ``claude`` on PATH; or a derive
    setting it cannot read (exit 2)."""


class ProviderUnavailable(RuntimeError):
    """The provider refused (rejected credential, usage limit). Fatal for this run: every
    later chunk would fail the same way, and each failed chunk is a paid call. Exit 4, nothing
    written, watermark untouched."""


class ExtractionIncomplete(RuntimeError):
    """A model call failed twice (network, server error, unusable reply), so its excerpts and
    the ones after them were never read. Exit 1. ``done`` counts the excerpts answered before
    it: their candidates are kept, and the watermark stops before the first one that was not."""

    done = 0


# ---------------------------------------------------------------------------
# sentence splitting
# ---------------------------------------------------------------------------
TRIGGER = re.compile(
    r"\b(is now|are now|now (?:uses|lives|runs|points)|switched to|moved to|renamed"
    r"|decided|decision|chose|pinned|set to|defaults? to|default is|lives in|lives at"
    r"|always|never|must|instead of|replaced by|replaces|version)\b",
    re.I,
)
# Splitting naively on (?<=[.!?])\s+ breaks inside abbreviations, truncating a claim at
# exactly the point that changes its meaning: "Never ship to the U.S. without a compliance
# review." -> "Never ship to the U.S."
_ABBREV = re.compile(
    r"""(?:^|[\s(\["'])"""
    r"(?:e\.g|i\.e|etc|vs|cf|al|approx|incl|excl|resp|no|fig|ca|mr|mrs|ms|dr|prof|sr|jr|st)\.$",
    re.I,
)
_INITIALISM = re.compile(r"""(?:^|[\s(\["'])(?:[A-Za-z]\.)+$""")
_BOUNDARY = re.compile(r"[.!?]\s+")


def split_sentences(text: str) -> list[str]:
    """Split into sentences without breaking inside an abbreviation."""
    parts: list[str] = []
    start = 0
    for m in _BOUNDARY.finditer(text):
        head = text[start : m.start() + 1]
        rest = text[m.end() :]
        if _ABBREV.search(head) or _INITIALISM.search(head):
            continue
        if not re.match(r"[A-Z`\"'(\[0-9]", rest):
            continue
        parts.append(head.strip())
        start = m.end()
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return [p for p in parts if p]


def regions_from_texts(texts: list[str], cap: int = MAX_REGIONS_PER_SESSION) -> list[str]:
    """The regex finds the sentence; the model gets its neighbours too."""
    seen: set[str] = set()
    regions: list[str] = []
    for t in texts:
        sents = split_sentences(t)
        for i, s in enumerate(sents):
            if not TRIGGER.search(s):
                continue
            region = " ".join(sents[max(0, i - 1) : i + 2]).strip()
            region = re.sub(r"\s+", " ", region)[:MAX_REGION_CHARS]
            k = region.lower()
            if len(region) >= 30 and k not in seen:
                seen.add(k)
                regions.append(region)
            if len(regions) >= cap:
                return regions
    return regions


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------
# `claude --effort` levels. Triple extraction is mechanical, so the default is the lowest.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "low"

ENV_KEYS = (
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
    "OPENAI_API_KEY",
    "MEMWARE_DERIVE_MODEL",
    "MEMWARE_DERIVE_EFFORT",
    "MEMWARE_DERIVE_PROVIDER",
)


def env_file() -> Path:
    return memware_home() / ".env"


def read_env(paths: list[Path] | None = None) -> dict[str, str]:
    """Merge ``.env`` files (first file wins for a key), then the process environment wins."""
    env: dict[str, str] = {}
    for p in paths if paths is not None else [env_file()]:
        if not p.exists():
            continue
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip().strip("'\""))
    for k in ENV_KEYS:
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


SYSTEM = """\
You extract DURABLE FACTS from excerpts of AI-agent work transcripts, as triples.

A triple is (subject, relation, value):
  subject  the named thing the fact is about  ("the ingest job")
  relation a short attribute, 1-3 words, lower case  ("pinned version")
  value    what that attribute currently is  ("0.22.1")

Keep a triple ONLY if all of these hold:
  - it would still be true and worth knowing WEEKS later, in a different session,
    without anyone re-checking it
  - it is a state of the world, a configuration, a decision, or a location — not
    an event that happened once, and not a measurement
  - every word of the value appears in the excerpt. Copy the identifiers,
    numbers, paths, flags and version strings EXACTLY. Never normalise them,
    never expand an abbreviation, never add a fact of your own.
  - the subject names the thing. The test: a determiner plus a generic noun with
    no name ("the table", "the repo", "the worker", "the job") names nothing —
    reject it, unless the excerpt names the thing ("the staging table", "the
    ingest worker"), and then use the excerpt's words.

REJECT (keep: false) — expect to reject MOST excerpts:
  - an instruction for the task at hand ("implement X", "run the tests then
    report", "do not switch branches") — orders are not knowledge
  - anything restating a prompt, a plan, a TODO, or what someone was asked to do
  - a description of what happened once ("the run failed", "I fixed the typo")
  - a measurement, on the same footing as an event: a count, a row total, a
    percentage, a rate, a size, a duration, an "N of M" figure ("4.2 million
    rows", "83% non-null", "91 tests", "3 of 5 checks")
  - transient state: the version a branch, build or install is currently at
    ("main is at 0.4.0", "the built wheel is 0.5.0"); the status of an issue, PR,
    run or check ("PR #12 is merged", "CI is red"); what a PR contains
  - a defect, a review finding or an open issue: it stops being true when
    someone fixes it ("known issue: retract skips confirmed rows", "must-fix:
    the docstring promises the wrong order")
  - for all three, ask: would the value need re-checking to know it is still
    true? A pinned or required version would not ("ruff is pinned to 0.16.5"); a
    current or built version would. A configured limit would not ("the retry
    limit is 5"); a count would. A fix, its cause, a workaround, or a by-design
    limitation would not; an open defect would.
  - a prediction, an intention, or an option under discussion — only what IS
  - anything whose subject or value would be a pronoun ("it", "this", "that")

Return ONLY a JSON array, one object per excerpt, in the SAME ORDER, with one
object for EVERY excerpt. "anchor" must be the excerpt's first six words copied
EXACTLY — it is how the caller checks alignment.

  [{"n": 1, "anchor": "first six words of excerpt one", "keep": true,
    "subject": "...", "relation": "...", "value": "..."},
   {"n": 2, "anchor": "first six words of excerpt two", "keep": false,
    "subject": "", "relation": "", "value": ""}]

No prose, no markdown fences."""


class Usage:
    def __init__(self) -> None:
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0


class OpenAIProvider:
    """Any OpenAI-compatible chat endpoint. Configure with OPENAI_BASE_URL, OPENAI_MODEL and
    OPENAI_API_KEY (environment or ``<memware home>/.env``). Eight excerpts per call — long
    arrays came back malformed from small models."""

    name = "openai"
    chunk = 8

    def __init__(self, env: dict[str, str]):
        self.base, self.model, self.key = self.settings(env)
        self.usage = Usage()
        missing = self.missing(env)
        if missing:
            raise ProviderConfigError(
                f"provider openai needs {', '.join(missing)} — set them in the environment or "
                f"in {env_file()} (or use --provider claude-code, which needs neither)"
            )

    @staticmethod
    def settings(env: dict[str, str]) -> tuple[str, str, str]:
        """(base URL, model, key) from the environment alone — ``--plan`` reads them too."""
        return (
            (env.get("OPENAI_BASE_URL") or "").rstrip("/"),
            env.get("MEMWARE_DERIVE_MODEL") or env.get("OPENAI_MODEL") or "",
            env.get("OPENAI_API_KEY", ""),
        )

    @classmethod
    def missing(cls, env: dict[str, str]) -> list[str]:
        names = ("OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_API_KEY")
        return [k for k, v in zip(names, cls.settings(env), strict=True) if not v]

    @staticmethod
    def destination(model: str, base: str) -> str:
        return f"{model} @ {base}"

    def describe(self) -> str:
        return self.destination(self.model, self.base)

    def _post(self, payload: dict[str, Any], timeout: int) -> dict[str, Any]:
        req = urllib.request.Request(
            self.base + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.key}",
                "User-Agent": f"memware-derive/{__version__}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)  # type: ignore[no-any-return]
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise ProviderUnavailable(
                    f"{self.base} rejected the credential (HTTP {e.code}); "
                    f"check OPENAI_API_KEY in {env_file()}"
                ) from e
            if e.code == 429:
                raise ProviderUnavailable(f"{self.base} is rate-limiting (HTTP 429)") from e
            raise

    def complete(self, system: str, user: str, timeout: int = 120) -> str:
        # Reasoning off, and a budget with headroom: this is mechanical extraction. Not every
        # model accepts the flag (some 400 on it), so a 400 is retried once without it.
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": 3000,
            "temperature": 0,
            "reasoning": {"enabled": False},
        }
        try:
            d = self._post(body, timeout)
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
            body.pop("reasoning")
            d = self._post(body, timeout)
        self.usage.calls += 1
        u = d.get("usage") or {}
        self.usage.prompt_tokens += int(u.get("prompt_tokens") or 0)
        self.usage.completion_tokens += int(u.get("completion_tokens") or 0)
        choice = (d.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content")
        if not content:
            raise RuntimeError(
                f"empty content from {self.model} (finish_reason={choice.get('finish_reason')!r})"
            )
        return str(content)


_LIMIT = re.compile(
    r"hit your (session|weekly|.*) limit|usage limit|rate.?limit|too many requests", re.I
)


def _neutral_cwd() -> Path:
    """The memware home (created if absent): a directory with no CLAUDE.md for the CLI to load."""
    return private_dir(memware_home())


def _windows_binary(binary: str) -> str:
    """The ``claude`` executable to run on Windows, by full path. An npm install puts a
    ``claude.cmd`` on PATH, and a batch file hands its arguments to cmd.exe, which would read the
    transcript text in them as commands: refused, rather than quoted and hoped for."""
    found = shutil.which(binary) or binary
    if found.lower().endswith((".cmd", ".bat")):
        raise ProviderConfigError(
            f"provider claude-code will not run {found}: a batch file passes the transcript text "
            "to cmd.exe. Install Claude Code's native claude.exe, or use --provider openai"
        )
    return found


class ClaudeCodeProvider:
    """The Claude Code CLI on your own subscription: ``claude -p`` with the API key unset.

    Nothing to configure. Each spawn carries a fixed startup cost, so excerpts go up in
    batches of 24 — a typical pass is a handful of spawns, not one per excerpt. Haiku by
    default: triple extraction is mechanical, and the groundedness gate makes a weaker model
    write less rather than wrong. Effort ``low`` by default, for the same reason.
    """

    name = "claude-code"
    chunk = 24

    def __init__(self, env: dict[str, str], model: str | None = None, binary: str = "claude"):
        self.model = self.resolve_model(env, model)
        self.effort = self.resolve_effort(env)
        self.binary = binary
        self._effort_flag: bool | None = None
        self.usage = Usage()
        if shutil.which(binary) is None:
            raise ProviderConfigError(
                f"provider claude-code needs the `{binary}` CLI on PATH "
                "(https://claude.com/claude-code), or use --provider openai"
            )
        if sys.platform == "win32":
            self.binary = _windows_binary(binary)

    @staticmethod
    def resolve_model(env: dict[str, str], model: str | None = None) -> str:
        return model or env.get("MEMWARE_DERIVE_MODEL") or "haiku"

    @staticmethod
    def resolve_effort(env: dict[str, str]) -> str:
        """The ``--effort`` level: ``MEMWARE_DERIVE_EFFORT`` (which ``--effort`` and
        ``derive.effort`` are folded into), else ``low``."""
        chosen = (env.get("MEMWARE_DERIVE_EFFORT") or DEFAULT_EFFORT).strip().lower()
        if chosen not in EFFORT_LEVELS:
            raise ProviderConfigError(
                f"unknown effort {chosen!r} for provider claude-code ({' | '.join(EFFORT_LEVELS)})"
            )
        return chosen

    @staticmethod
    def destination(model: str, binary: str = "claude") -> str:
        return f"{model} via {binary} -p (subscription)"

    def describe(self) -> str:
        return self.destination(self.model, self.binary)

    def _accepts_effort(self) -> bool:
        """Whether the installed ``claude`` lists ``--effort``. An older one fails a spawn on an
        unknown option, so the flag goes only to a binary that names it; if the probe itself
        fails, the spawn runs without the flag, as it did before the flag existed."""
        if self._effort_flag is None:
            try:
                out = subprocess.run(
                    [self.binary, "--help"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8" if sys.platform == "win32" else None,
                    errors="replace" if sys.platform == "win32" else None,
                    timeout=30,
                    stdin=subprocess.DEVNULL,
                    cwd=str(_neutral_cwd()),
                )
                self._effort_flag = "--effort" in (out.stdout or "")
            except (OSError, subprocess.SubprocessError):
                self._effort_flag = False
        return self._effort_flag

    def complete(self, system: str, user: str, timeout: int = 300) -> str:
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}  # subscription
        # Mechanical extraction: thinking buys nothing here. MAX_THINKING_TOKENS=0 is the
        # whole switch on Haiku 4.5 (measured: 450 -> 0 thinking tokens, 5.4 s -> 1.2 s per
        # spawn). It is not on Haiku 5.5, which thinks adaptively and ignores it: there the
        # --effort level below is what bounds the thinking, so both are set.
        env["MAX_THINKING_TOKENS"] = "0"
        # The child loads the user's plugins, memware's among them. Without these its hooks
        # would start a derive of their own (a run refused on a usage limit then restarted
        # itself through every child, one spawn every few seconds), sync, back up, inject
        # context into this prompt and send it to the relevance filter. HOOKS_OFF makes every
        # hook command a no-op; NO_CAPTURE keeps an older memware on the child's PATH out of
        # the store and off the filter.
        env[HOOKS_OFF_ENV] = "1"
        env[NO_CAPTURE_ENV] = "1"
        # A tool-less, project-free call. Measured without these: Haiku reached for a tool on
        # a third of the batches (stop_reason tool_use, rc 1) and answered another third in
        # prose about "the project", because the CLI had loaded the cwd's CLAUDE.md and memory
        # into its system prompt. Not --bare: that skips the subscription login.
        argv = [
            self.binary,
            "-p",
            user,
            "--model",
            self.model,
            "--output-format",
            "json",
            "--system-prompt",
            system,
            "--max-turns",
            "1",
            "--tools",
            "",
            "--no-session-persistence",
            "--exclude-dynamic-system-prompt-sections",
        ]
        if self._accepts_effort():
            argv += ["--effort", self.effort]
        p = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            # claude prints UTF-8, and Windows would decode it in the ANSI code page
            encoding="utf-8" if sys.platform == "win32" else None,
            errors="replace" if sys.platform == "win32" else None,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,  # else claude waits 3 s for piped stdin
            cwd=str(_neutral_cwd()),  # never a project directory
        )
        raw = (p.stdout or "").strip()
        try:
            d = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            d = {}
        text = str(d.get("result") or "") if isinstance(d, dict) else ""
        failed = p.returncode != 0 or not isinstance(d, dict) or not d or bool(d.get("is_error"))
        # A successful reply is the model's own words, and a belief about rate limits or usage
        # limits would match _LIMIT and abort every run. Only stderr, or the output of a call
        # that failed, can be a limit notice.
        blob = p.stderr or ""
        if failed:
            blob += f"\n{text}\n{raw if not d else ''}"
        if _LIMIT.search(blob):
            raise ProviderUnavailable(f"claude reported a usage limit: {blob.strip()[:160]!r}")
        if p.returncode != 0 or (isinstance(d, dict) and d.get("is_error")):
            raise RuntimeError(f"claude -p failed (rc {p.returncode}): {(p.stderr or raw)[:200]!r}")
        self.usage.calls += 1
        u = d.get("usage") or {} if isinstance(d, dict) else {}
        self.usage.prompt_tokens += (
            int(u.get("input_tokens") or 0)
            + int(u.get("cache_read_input_tokens") or 0)
            + int(u.get("cache_creation_input_tokens") or 0)
        )
        self.usage.completion_tokens += int(u.get("output_tokens") or 0)
        if not text:
            raise RuntimeError("claude -p returned no result text")
        return text


def make_provider(name: str, env: dict[str, str], model: str | None = None) -> Any:
    if name == "claude-code":
        return ClaudeCodeProvider(env, model=model)
    if name == "openai":
        if model:
            env = {**env, "MEMWARE_DERIVE_MODEL": model}
        return OpenAIProvider(env)
    raise ProviderConfigError(f"unknown provider {name!r} (claude-code | openai)")


def provider_plan(
    name: str, env: dict[str, str], model: str | None = None
) -> tuple[str, int, str | None]:
    """(destination, excerpts per call, why a run would refuse to start — or None).

    Read from flags, config and environment alone; no provider is constructed. The
    constructors refuse on a machine with no ``claude`` and no ``OPENAI_*``, and that is the
    machine whose owner most wants ``--plan`` before setting either up. The destination is
    the string the provider's own ``describe()`` prints in a run."""
    if name == "claude-code":
        where = ClaudeCodeProvider.destination(ClaudeCodeProvider.resolve_model(env, model))
        why = None if shutil.which("claude") else "`claude` is not on PATH"
        return where, ClaudeCodeProvider.chunk, why
    if name == "openai":
        if model:
            env = {**env, "MEMWARE_DERIVE_MODEL": model}
        base, chosen, _ = OpenAIProvider.settings(env)
        missing = OpenAIProvider.missing(env)
        where = OpenAIProvider.destination(chosen or "(no model)", base or "(no endpoint)")
        return where, OpenAIProvider.chunk, (f"{', '.join(missing)} not set" if missing else None)
    raise ProviderConfigError(f"unknown provider {name!r} (claude-code | openai)")


# ---------------------------------------------------------------------------
# the deterministic backstop
# ---------------------------------------------------------------------------
TASK_SHAPE = re.compile(
    r"^(the (task|agent|work|change|implementation)\b.*\bmust be\b"
    r"|implement\b|do not (switch|touch|push|force)\b|run the\b|report back\b)",
    re.I,
)
DEICTIC = {
    "it",
    "this",
    "that",
    "they",
    "he",
    "she",
    "we",
    "you",
    "them",
    "the same",
    "the above",
    "the following",
    "there",
    "here",
    "n/a",
    "none",
}
_STOP = {
    "a",
    "an",
    "the",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "to",
    "of",
    "in",
    "on",
    "at",
    "for",
    "and",
    "or",
    "as",
    "by",
    "it",
    "its",
    "this",
    "that",
    "with",
    "from",
    "into",
    "now",
    "not",
    "no",
    "has",
    "have",
    "had",
    "will",
    "s",
    "t",
}


GENERIC_NOUNS = wordset(
    """
    table tables repo repository worker workers job jobs service services database db project
    app application system server file config script tool test tests suite branch build
    pipeline model module package library feature code codebase process task run queue cache
    index store schema container cluster environment env machine client component page site
    function endpoint bucket folder directory team user
    """
)
_DETERMINERS = wordset("the a an this that these those our my your its their")


def _words(s: str) -> list[str]:
    return re.sub(r"[^a-z0-9 ]", " ", s.lower()).split()


def vague_subject(subject: str) -> bool:
    """A generic noun with no name: "the table", "repo". The prompt asks for the name; this is
    the same test with no model."""
    words = [w for w in _words(subject) if w not in _DETERMINERS]
    return len(words) == 1 and words[0] in GENERIC_NOUNS


def anchor_ok(region: str, anchor: str) -> bool:
    """Did the model answer about the excerpt we asked about? A batched call once drifted its
    own numbering; the echoed anchor is how that is caught."""
    if not anchor:
        return False
    want, got = _words(region)[:6], _words(anchor)[:6]
    if not want or not got:
        return False
    overlap = len(set(want) & set(got))
    return overlap >= max(2, min(len(want), len(got)) - 2)


def grounded(value: str, region: str) -> bool:
    """Every content word of the value must occur in the evidence. THIS IS THE BACKSTOP."""
    have = set(_words(region))
    want = [w for w in _words(value) if w not in _STOP]
    if not want:
        return False
    return all(w in have for w in want)


def validate(item: dict[str, Any], region: str) -> tuple[dict[str, str] | None, str | None]:
    """Deterministic admission. Returns (candidate, None) or (None, reason)."""
    if not item.get("keep"):
        return None, "model rejected"
    if not anchor_ok(region, str(item.get("anchor") or "")):
        return None, "MISALIGNED: anchor does not match this excerpt"
    subject = re.sub(r"\s+", " ", str(item.get("subject") or "").strip())
    relation = re.sub(r"\s+", " ", str(item.get("relation") or "").strip()).lower()
    value = re.sub(r"\s+", " ", str(item.get("value") or "").strip())
    if not subject or not relation or not value:
        return None, "incomplete triple"
    if subject.lower() in DEICTIC or value.lower() in DEICTIC:
        return None, "deictic subject or value"
    if vague_subject(subject):
        return None, "vague subject: a generic noun with no name"
    if len(subject) > MAX_SUBJECT_CHARS:
        return None, "subject too long — a sentence, not a thing"
    if len(relation.split()) > MAX_RELATION_WORDS:
        return None, "relation too long — a clause, not an attribute"
    if len(value) > MAX_VALUE_CHARS:
        return None, "value too long — a summary, not a fact"
    if len(value) < 2 and not (value.isdigit() and names_setting(relation)):
        # A one-character value is usually a fragment, but "5" for a retry limit is a setting.
        return None, "value too short"
    if TASK_SHAPE.match(value):
        return None, "task instruction, not a fact"
    order = instruction_shaped(subject, relation, value)
    if order is not None:  # the excerpt may be a pasted document speaking to the agent
        return None, f"instruction-shaped: {order}"
    if not grounded(value, region):
        return None, "NOT GROUNDED: value contains words the excerpt does not"
    cls = classify(subject, relation, value)
    if cls is not None:
        return None, f"{label(cls)}: {DESCRIBE[cls]}, a snapshot rather than a durable fact"
    return {"subject": subject, "relation": relation, "value": value}, None


_NOT_AN_ARRAY = re.compile(
    r"(?<=[^\W_])(?<!json)\[\s*\]|^\s*[-*+] +\[\] +\S|\[ +\] +\S", re.MULTILINE
)
"""Empty brackets that are not the empty answer: ``items[]`` in code (but not a fence's
``json[]``), a ``- [ ] run the tests`` checkbox. Narrow on purpose: a model may write a sentence around a plain ``[]``, and refusing that
would hold the watermark at excerpts it did read."""


def parse_model_json(raw: str) -> list[Any]:
    """Parse the array; if that fails, salvage the objects that are intact."""
    s = raw.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    i, j = s.find("["), s.rfind("]")
    if i != -1 and j != -1:
        try:
            got = json.loads(s[i : j + 1])
            if got or not _NOT_AN_ARRAY.search(s):
                return got if isinstance(got, list) else [got]
        except json.JSONDecodeError:
            pass
    salvaged = []
    for m in re.finditer(r"\{[^{}]*\}", s):
        try:
            o = json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(o, dict) and "n" in o:
            salvaged.append(o)
    if salvaged:
        return salvaged
    raise ValueError(f"no usable JSON in model output: {raw[:200]!r}")


def _call_chunk(
    provider: Any, chunk: list[str], verbose: bool = False
) -> dict[int, dict[str, Any]]:
    """The model's answers by excerpt, numbered from 1 in every call: a model tends to start
    there whatever number it is shown, and its answers would land on another call's excerpts."""
    numbered = "\n\n".join(f"[{i}] {r}" for i, r in enumerate(chunk, 1))
    for attempt in (1, 2):
        try:
            items = parse_model_json(provider.complete(SYSTEM, numbered))
            by_n = {i["n"]: i for i in items if isinstance(i, dict) and isinstance(i.get("n"), int)}
            answers = {n: item for n, item in by_n.items() if 1 <= n <= len(chunk)}
            # Prose that cites excerpt [1] parses as the list [1], which answers nothing.
            if items and not answers:
                raise ValueError("the reply answers none of the excerpts it was asked about")
            return answers
        except (ProviderUnavailable, ProviderConfigError):
            raise
        except Exception as e:
            if attempt == 2:
                if verbose:
                    print(f"    ! chunk failed: {type(e).__name__}: {e}", file=sys.stderr)
                # The class only: a provider's message can quote the model's output.
                raise ExtractionIncomplete(
                    f"a model call failed twice ({type(e).__name__}; --verbose shows it), "
                    "so the watermark stops before the excerpts it did not read"
                ) from e
            time.sleep(1)
    raise AssertionError("unreachable")


def derive_triples(
    provider: Any,
    regions: list[str],
    verbose: bool = False,
    incomplete: list[ExtractionIncomplete] | None = None,
) -> list[tuple[int, dict[str, str] | None, str | None]]:
    """[(region_index, candidate_or_None, reject_reason_or_None)] — gate-checked.

    A chunk that fails twice stops the pass and raises :class:`ExtractionIncomplete`. A caller
    that passes ``incomplete`` gets the error appended there instead, and the results for the
    ``done`` excerpts answered before it."""
    if not regions:
        return []
    by_n: dict[int, dict[str, Any]] = {}
    size = int(getattr(provider, "chunk", 8))
    for off in range(0, len(regions), size):
        try:
            answers = _call_chunk(provider, regions[off : off + size], verbose)
        except ExtractionIncomplete as e:
            if incomplete is None:
                raise
            e.done = off
            incomplete.append(e)
            regions = regions[:off]
            break
        by_n.update({off + n: it for n, it in answers.items()})
    out: list[tuple[int, dict[str, str] | None, str | None]] = []
    for i, region in enumerate(regions, 1):
        item = by_n.get(i)
        if not item:
            out.append((i - 1, None, "no answer for this excerpt"))
            continue
        cand, why = validate(item, region)
        out.append((i - 1, cand, why))
    return out


# ---------------------------------------------------------------------------
# evidence (read only) and the watermark
# ---------------------------------------------------------------------------
def open_readonly(db_path: str | os.PathLike[str]) -> sqlite3.Connection:
    """A handle SQLite itself refuses to write through (``PRAGMA query_only``).

    Not a ``file:...?mode=ro`` URI: the store is a WAL database, and a read-only URI open
    fails whenever the ``-wal``/``-shm`` side files are absent, which is the normal state
    between writers on some SQLite builds. ``query_only`` gives the same guarantee — every
    write through this handle raises — without that failure.
    """
    p = Path(db_path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"no memware database at {p}")
    conn = sqlite3.connect(str(p), timeout=5)
    conn.execute("PRAGMA query_only = 1")
    conn.row_factory = sqlite3.Row
    return conn


def state_path(db_path: str | os.PathLike[str]) -> Path:
    """Beside the database, so a scratch db can never advance the live one."""
    p = Path(db_path).expanduser()
    return p.with_name(p.name + ".derive.json")


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {"watermark": 0, "runs": 0, "last_run": None}
    if not isinstance(data, dict):
        return {"watermark": 0, "runs": 0, "last_run": None}
    data.setdefault("watermark", 0)
    data.setdefault("runs", 0)
    data.setdefault("last_run", None)
    return data


def stored_watermark(path: Path) -> int | None:
    """The watermark the state file holds; None when there is no file or it cannot be read."""
    try:
        return int(load_state(path)["watermark"]) if path.exists() else None
    except (OSError, TypeError, ValueError):
        return None


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(path)


class RunLock:
    """One derive at a time per state file. Two session-start hooks firing together (or a
    hook beside a manual run) would both read the same watermark and derive the same turns
    twice. The lock file holds the pid; a dead pid is taken over."""

    def __init__(self, state_file: Path):
        self.path = state_file.with_name(state_file.name + ".lock")
        self.held = False

    def acquire(self) -> bool:
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    pid = int(self.path.read_text().strip() or 0)
                except (ValueError, OSError):
                    pid = 0
                if pid and _pid_alive(pid):
                    return False
                self.path.unlink(missing_ok=True)  # stale: the holder is gone
                continue
            with os.fdopen(fd, "w") as fh:
                fh.write(str(os.getpid()))
            self.held = True
            return True
        return False

    def release(self) -> None:
        if self.held:
            self.path.unlink(missing_ok=True)
            self.held = False


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        return _win_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


if sys.platform == "win32":

    def _win_pid_alive(pid: int) -> bool:
        """``os.kill(pid, 0)`` is no probe on Windows: it terminates the process. A handle to a
        live process is not yet signalled; one that cannot be opened for lack of rights belongs
        to a process that exists; any other failure means no such process."""
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        synchronize, query_limited, access_denied, wait_timeout = 0x100000, 0x1000, 5, 0x102
        if not 0 < pid <= 0xFFFFFFFF:
            return False
        handle = kernel32.OpenProcess(synchronize | query_limited, False, pid)
        if not handle:
            return bool(ctypes.get_last_error() == access_denied)
        try:
            return bool(kernel32.WaitForSingleObject(handle, 0) == wait_timeout)
        finally:
            kernel32.CloseHandle(handle)


def last_run_age_hours(state: dict[str, Any]) -> float | None:
    return age_hours(state.get("last_run"))


FAILED_RUN_BACKOFF_HOURS = 1.0
"""How long a throttled run (``--if-stale``, which the plugin's session-start hook passes) waits
after a failed one. A failure saves no ``last_run``, so without it every session start would
retry at once; a usage limit refuses every retry until it resets, and each retry is a
``claude -p`` spawn. Never longer than the ``--if-stale`` window the caller asked for."""


def last_failure_age_hours(state: dict[str, Any]) -> float | None:
    return age_hours(state.get("last_failure"))


def _record_success(sp: Path, state: dict[str, Any], head: int) -> None:
    """Advance the watermark to ``head``, count the run and clear any recorded failure. It never
    goes back: a capped ``--since 0`` run ends far behind what earlier runs already read."""
    state.update(
        watermark=max(head, int(state["watermark"])),
        runs=state["runs"] + 1,
        last_run=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    state.pop("last_failure", None)
    state.pop("last_error", None)
    save_state(sp, state)


def _record_failure(sp: Path, error: BaseException) -> None:
    """Note a failed ``--apply`` run in the state file: when, and the error's class only (a
    provider's message can quote the model's output). Watermark, ``runs`` and ``last_run`` are
    left as they were. A state file that cannot be written loses only the backoff."""
    state = load_state(sp)
    state.update(
        last_failure=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        last_error=type(error).__name__,
    )
    with contextlib.suppress(OSError):
        save_state(sp, state)


ROLES = ("user", "assistant")

SOURCES = ("interactive", "all")
"""The values of ``derive.sources``. ``interactive`` is the default."""

HEADLESS_ENTRYPOINTS = ("sdk-cli", "sdk-ts", "sdk-py", "claude-code-github-action", "mcp")
"""The entrypoints Claude Code itself treats as non-interactive: ``claude -p`` (``sdk-cli``),
the TypeScript and Python Agent SDKs, the GitHub Action and ``claude mcp serve``. Under
``derive.sources interactive`` a turn with one of these is skipped. Every other value is read,
including one this list does not name (the IDE extensions and the desktop app have their own)
and a turn with none, which a parser that cannot know leaves NULL. An allow-list of ``cli``
would drop those without a word."""


def sources_setting() -> str:
    """``derive.sources`` from the config; a value other than :data:`SOURCES` refuses (exit 2)
    rather than falling back to a guess about which sessions to read."""
    value = get_dotted(load_config(), "derive.sources") or SOURCES[0]
    if value not in SOURCES:
        raise ProviderConfigError(
            f"derive.sources is {value!r}; expected interactive or all "
            "(`memware config derive.sources interactive`)"
        )
    return str(value)


def _sources_clause(sources: str) -> tuple[str, tuple[str, ...]]:
    """The condition a turn query ANDs on for ``sources``, and its arguments."""
    if sources == "all":
        return "", ()
    marks = ",".join("?" * len(HEADLESS_ENTRYPOINTS))
    return f" AND (entrypoint IS NULL OR entrypoint NOT IN ({marks}))", HEADLESS_ENTRYPOINTS


def turns_since(conn: sqlite3.Connection, watermark: int, sources: str) -> int:
    """The user and assistant turns past the watermark that ``sources`` reads."""
    clause, args = _sources_clause(sources)
    marks = ",".join("?" * len(ROLES))
    row = conn.execute(
        f"SELECT count(*) FROM turn WHERE id > ? AND role IN ({marks}){clause}",
        (watermark, *ROLES, *args),
    ).fetchone()
    return int(row[0])


def sessions_with_new_turns(
    conn: sqlite3.Connection,
    watermark: int,
    roles: tuple[str, ...] = ROLES,
    max_sessions: int = MAX_SESSIONS,
    sources: str = "interactive",
) -> tuple[list[str], int | None]:
    """(sessions, last turn this run may read). The sessions gained a turn since the last run,
    oldest new evidence first — so a backlog drains in the order the work happened
    (``valid_from`` is event time). Past ``max_sessions`` the run stops just before the first
    session it leaves out, for every session: that turn is where the watermark goes, so the next
    run starts there and neither skips a session nor reads a turn twice. None when all fit."""
    clause, args = _sources_clause(sources)
    marks = ",".join("?" * len(roles))
    rows = conn.execute(
        f"SELECT session, MIN(id) AS first_new FROM turn WHERE id > ? AND role IN ({marks})"
        f"{clause} GROUP BY session ORDER BY first_new LIMIT ?",
        (watermark, *roles, *args, max_sessions + 1),
    ).fetchall()
    last = int(rows[max_sessions]["first_new"]) - 1 if len(rows) > max_sessions else None
    return [str(r["session"]) for r in rows[:max_sessions]], last


def new_turns(
    conn: sqlite3.Connection,
    session: str,
    watermark: int,
    roles: tuple[str, ...] = ROLES,
    limit: int = MAX_TURNS_PER_SESSION,
    sources: str = "interactive",
    last: int | None = None,
) -> list[sqlite3.Row]:
    """The session's turns past the watermark, up to turn ``last`` when it is given."""
    clause, args = _sources_clause(sources)
    if last is not None:
        clause += f" AND id <= {int(last)}"
    marks = ",".join("?" * len(roles))
    return list(
        conn.execute(
            f"SELECT id, session, seq, ts, role, text FROM turn "
            f"WHERE session=? AND id > ? AND role IN ({marks}){clause} ORDER BY seq LIMIT ?",
            (session, watermark, *roles, *args, limit),
        ).fetchall()
    )


def max_turn_id(conn: sqlite3.Connection, roles: tuple[str, ...] = ROLES) -> int:
    marks = ",".join("?" * len(roles))
    row = conn.execute(
        f"SELECT MAX(id) AS m FROM turn WHERE role IN ({marks})", tuple(roles)
    ).fetchone()
    return int(row["m"] or 0)


def status(conn: sqlite3.Connection, db_path: str | os.PathLike[str]) -> dict[str, Any]:
    """What ``memware stats`` reports about derive, read-only: whether the plugin hook may run
    it, whether it has ever applied, and how far the watermark trails the transcripts. A store
    whose derive never ran and one whose derive found nothing both have no beliefs; these
    fields are what tell them apart."""
    sp = state_path(db_path)
    state = load_state(sp)
    watermark = int(state["watermark"])
    cfg = load_config()
    sources = str(get_dotted(cfg, "derive.sources") or SOURCES[0])  # a run refuses a bad value
    pending = turns_since(conn, watermark, "all" if sources == "all" else "interactive")
    age = last_run_age_hours(state)
    failed = last_failure_age_hours(state)
    return {
        "auto": bool(get_dotted(cfg, "derive.auto")),
        "sources": sources,
        "state_file": str(sp),
        "runs": int(state["runs"]),
        "last_run": state["last_run"],
        "last_run_age_hours": None if age is None else round(age, 1),
        "last_failure": state.get("last_failure"),
        "last_failure_age_hours": None if failed is None else round(failed, 1),
        "last_error": state.get("last_error"),
        "watermark": watermark,
        "max_turn_id": max_turn_id(conn),
        "turns_pending": int(pending),
    }


def source_pointer(session: str, turn_id: int) -> str:
    """Where the claim was read; resolves with ``memware read <session> --around <turn_id>``."""
    return f"memware:session/{session}/turn/{turn_id}"


def valid_from_of(turn: Any) -> str | None:
    """The turn's event time at second precision, or None to let the ledger stamp now."""
    ts = str(turn["ts"] or "").strip()
    if not ts:
        return None
    m = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})", ts)
    return (m.group(1) + "Z") if m else None


def gather_regions(
    conn: sqlite3.Connection,
    sessions: list[str],
    watermark: int,
    sources: str = "interactive",
    last: int | None = None,
) -> list[tuple[str, sqlite3.Row, str]]:
    """(session, owning turn, region) for every trigger region in the new turns of these
    sessions. Regions are built per turn so each keeps the identity of the turn it came
    from — that turn id is the source pointer. Gathered across sessions before any model
    call so the provider can batch as it likes."""
    out: list[tuple[str, sqlite3.Row, str]] = []
    for session in sessions:
        seen: set[str] = set()
        n = 0
        for t in new_turns(conn, session, watermark, sources=sources, last=last):
            for region in regions_from_texts(
                [str(t["text"] or "")], cap=MAX_REGIONS_PER_SESSION - n
            ):
                k = region.lower()
                if k in seen:
                    continue
                seen.add(k)
                out.append((session, t, region))
                n += 1
            if n >= MAX_REGIONS_PER_SESSION:
                break
    return out


def candidates_from(
    provider: Any,
    gathered: list[tuple[str, sqlite3.Row, str]],
    verbose: bool = False,
    rejects: dict[str, int] | None = None,
    incomplete: list[ExtractionIncomplete] | None = None,
) -> list[dict[str, Any]]:
    """Every admissible triple with its evidence. ``rejects`` tallies reason -> count: a jump in
    "no answer" means the model started truncating; a jump in "NOT GROUNDED" means it started
    inventing — both look like a quiet night from the outside. ``incomplete`` is
    :func:`derive_triples`'s."""
    if not gathered:
        return []
    regions = [g[2] for g in gathered]
    per_session: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for idx, cand, why in derive_triples(provider, regions, verbose, incomplete):
        session, turn, region = gathered[idx]
        if cand is None:
            if rejects is not None and why:
                key = why.split(":")[0]
                rejects[key] = rejects.get(key, 0) + 1
            if verbose and why:
                print(f"    reject [{why}] {region[:100]}", file=sys.stderr)
            continue
        if per_session.get(session, 0) >= MAX_CANDIDATES_PER_SESSION:
            continue
        per_session[session] = per_session.get(session, 0) + 1
        out.append(
            {
                **cand,
                "source": source_pointer(session, int(turn["id"])),
                "valid_from": valid_from_of(turn),
                "region": region,
                "session": session,
                "turn_id": int(turn["id"]),
            }
        )
    return out


def dedupe_run(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One assert per (subject, relation, value) per run — repeating a triple would inflate
    the incumbent's use_count, a retrieval signal, from the write path."""
    out, seen = [], set()
    for c in candidates:
        k = (c["subject"].lower(), c["relation"].lower(), c["value"].lower())
        if k in seen:
            continue
        seen.add(k)
        out.append(c)
    return out


# ---------------------------------------------------------------------------
# writing — through the ledger, never through the read handle
# ---------------------------------------------------------------------------
def write_candidate(cand: dict[str, Any], store: Store) -> dict[str, Any]:
    r = assert_belief(
        store,
        cand["subject"],
        cand["relation"],
        cand["value"],
        valid_from=cand.get("valid_from"),
        source=cand["source"],
        reliability=RELIABILITY,
        policy=POLICY,
    )
    return {"outcome": r.outcome.value, "belief_id": r.belief_id, "review_id": r.review_id}


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------
def run(a: argparse.Namespace) -> int:
    db = str(Path(a.db).expanduser())
    sp = Path(a.state).expanduser() if a.state else state_path(db)
    state = load_state(sp)
    say = (lambda *x, **k: None) if a.quiet else print

    if a.if_stale is not None:
        if a.auto and not get_dotted(load_config(), "derive.auto"):
            return EXIT_OK  # hook-driven and not switched on: stay silent
        age = last_run_age_hours(state)
        if age is not None and age < a.if_stale:
            say(f"skipped: last run {age:.1f}h ago (< {a.if_stale}h)")
            return EXIT_OK
        failed = last_failure_age_hours(state)
        backoff = min(FAILED_RUN_BACKOFF_HOURS, a.if_stale)
        if failed is not None and failed < backoff:
            say(
                f"skipped: the last attempt failed {failed * 60:.0f} min ago "
                f"({state.get('last_error') or 'error'}); retrying after {backoff:g}h"
            )
            return EXIT_OK

    if a.plan:
        return plan(a, db, sp, state)

    lock = RunLock(sp)
    if not lock.acquire():
        say(f"skipped: another derive is running ({lock.path})")
        return EXIT_OK
    try:
        return _run_locked(a, db, sp, state, say)
    except (ProviderConfigError, FileNotFoundError):
        raise  # refused before any call: nothing to back off from, and it repeats for free
    except Exception as e:
        if a.apply:
            _record_failure(sp, e)
        raise
    finally:
        lock.release()


def chosen_provider(a: argparse.Namespace, env: dict[str, str]) -> tuple[str, str | None]:
    """(provider name, model or None): the flag, then the environment, then the config."""
    cfg = load_config()
    name = (
        a.provider
        or env.get("MEMWARE_DERIVE_PROVIDER")
        or str(get_dotted(cfg, "derive.provider") or "claude-code")
    )
    model = a.model or get_dotted(cfg, "derive.model")
    return name, str(model) if model else None


def with_effort(a: argparse.Namespace, env: dict[str, str]) -> dict[str, str]:
    """``env`` with the effort level the run asked for: the flag, then the config, then the
    environment already in it — the order the model is resolved in."""
    effort = a.effort or get_dotted(load_config(), "derive.effort")
    return {**env, "MEMWARE_DERIVE_EFFORT": str(effort)} if effort else env


def plan(a: argparse.Namespace, db: str, sp: Path, state: dict[str, Any]) -> int:
    """``--plan``: every excerpt a run would send and where it would go — then stop.

    The same watermark, session cap and region dedupe as a run (``gather_regions`` is the
    run's own), but no provider is built, no model is called and nothing is written: not the
    ledger, not the watermark, not the run lock, which a read-only view has no reason to hold.
    ``--quiet`` keeps the summary and drops the excerpts."""
    env = read_env()
    name, model = chosen_provider(a, env)
    where, default_chunk, why = provider_plan(name, env, model)
    chunk = a.chunk or default_chunk
    sources = sources_setting()
    watermark = a.since if a.since is not None else int(state["watermark"])
    say = (lambda *x, **k: None) if a.quiet else print

    conn = open_readonly(db)
    try:
        head = max_turn_id(conn)
        counts = {s: turns_since(conn, watermark, s) for s in SOURCES}
        sessions, last = sessions_with_new_turns(
            conn, watermark, max_sessions=a.max_sessions, sources=sources
        )
        if last is not None:
            head = last
        gathered = gather_regions(conn, sessions, watermark, sources, last)
    finally:
        conn.close()

    say(f"db          : {db}")
    say(f"state       : {sp}")
    say(f"watermark   : {watermark} -> {head} ({head - watermark} new turns)")
    say("mode        : PLAN (no model call, no writes)\n")
    # Numbered across the whole run. In a run each model call numbers its own excerpts from 1.
    for n, (session, turn, region) in enumerate(gathered, 1):
        say(f"  [{n}] {region}")
        say(f"      session {session}  source {source_pointer(session, int(turn['id']))}")
    if gathered:
        say("")
    print(f"sources     : {sources} (derive.sources)")
    print(f"turns       : {_counts_line(counts)}")
    print(f"sessions    : {len(sessions)} with new turns{_capped(a, last)}")
    print(f"excerpts    : {len(gathered)}  ({sum(len(g[2]) for g in gathered):,} chars)")
    print(f"model calls : {-(-len(gathered) // chunk)}  ({len(gathered)} excerpts / chunk {chunk})")
    print(f"destination : {name}: {where}")
    if why:
        print(f"not ready   : {why} — a run would exit {EXIT_CONFIG} and send nothing")
    say("watermark   : NOT advanced (plan)")
    return EXIT_OK


def _capped(a: argparse.Namespace, last: int | None) -> str:
    """What a run that left sessions out says about the rest."""
    if last is None:
        return ""
    return " (capped); " + (
        "the next run reads the rest" if a.since is None else f"--since {last} reads on"
    )


def _counts_line(counts: dict[str, int]) -> str:
    """How many new turns each ``derive.sources`` value reads, so the cost of the choice shows."""
    return ", ".join(f"{n:,} under {s}" for s, n in counts.items()) + " (new since the watermark)"


def _run_locked(a: argparse.Namespace, db: str, sp: Path, state: dict[str, Any], say: Any) -> int:
    sources = sources_setting()  # before the provider: a bad setting sends nothing
    env = read_env()
    provider_name, model = chosen_provider(a, env)
    provider = make_provider(provider_name, with_effort(a, env), model=model)
    if a.chunk:
        provider.chunk = a.chunk
    watermark = a.since if a.since is not None else int(state["watermark"])

    conn = open_readonly(db)
    try:
        head = max_turn_id(conn)
        sessions, last = sessions_with_new_turns(
            conn, watermark, max_sessions=a.max_sessions, sources=sources
        )
        if last is not None:
            head = last
        say(f"db          : {db}")
        say(f"state       : {sp}")
        say(f"watermark   : {watermark} -> {head} ({head - watermark} new turns)")
        say(f"sources     : {sources} (derive.sources)")
        say(f"turns       : {_counts_line({s: turns_since(conn, watermark, s) for s in SOURCES})}")
        say(f"sessions    : {len(sessions)} with new turns{_capped(a, last)}")
        if not sessions:
            if a.apply:
                _record_success(sp, state, head)
            return EXIT_OK
        say(f"provider    : {provider.describe()}")
        say(
            f"mode        : "
            f"{'APPLY (writes)' if a.apply else 'dry run (excerpts go to the model, no writes)'}\n"
        )
        gathered = gather_regions(conn, sessions, watermark, sources, last)
    finally:
        conn.close()

    rejects: dict[str, int] = {}
    failed: list[ExtractionIncomplete] = []
    candidates = candidates_from(
        provider, gathered, verbose=a.verbose, rejects=rejects, incomplete=failed
    )
    before = int(state["watermark"])
    if failed:
        # Excerpts go up session by session, so turn ids are not in call order: stop before the
        # lowest turn left unread. A candidate past that turn is dropped, as the retry reads its
        # turn again: written now, a conflict would open the same review twice.
        head = min(int(turn["id"]) for _, turn, _ in gathered[failed[0].done :]) - 1
        candidates = [c for c in candidates if c["turn_id"] <= head]
    candidates = dedupe_run(candidates)

    counts: dict[str, int] = {}
    if a.apply and candidates:
        with Store(db) as store:
            for c in candidates:
                r = write_candidate(c, store)
                outcome = str(r.get("outcome", "error"))
                counts[outcome] = counts.get(outcome, 0) + 1
                note = f"  -> {outcome}" + (
                    f" (review {r.get('review_id')})" if outcome == "pending_review" else ""
                )
                say(f"  {c['subject']} | {c['relation']} = {c['value']}")
                say(f"      valid_from {c['valid_from'] or '(now)'}  source {c['source']}{note}")
    else:
        for c in candidates:
            counts["would_write"] = counts.get("would_write", 0) + 1
            say(f"  {c['subject']} | {c['relation']} = {c['value']}")
            say(f"      valid_from {c['valid_from'] or '(now)'}  source {c['source']}")

    if a.apply:
        if failed:  # keep the progress; run() records the failure, and this is not a run
            save_state(sp, {**state, "watermark": max(head, before)})
        else:
            _record_success(sp, state, head)

    u = provider.usage
    say(
        f"\ncandidates  : {len(candidates)}  "
        + "  ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    )
    say(
        "rejected    : "
        + (
            "  ".join(f"{k}={v}" for k, v in sorted(rejects.items(), key=lambda kv: -kv[1]))
            or "none"
        )
    )
    say(
        f"excerpts    : {len(gathered)}  llm calls: {u.calls}  {u.prompt_tokens:,} in / {u.completion_tokens:,} out"
    )
    if a.apply:
        moved = head > before if failed else head >= before
        say(f"watermark   : {'advanced to' if moved else 'stays at'} {max(head, before)}")
        if failed and head < before:  # a --since run: the next plain one starts past these
            say(f"retry       : --since {head}   (nothing past turn {head} was written)")
        say("review      : memware review list   (conflicts wait there, nothing was overwritten)")
    else:
        say("watermark   : NOT advanced (dry run)")
    if failed:
        raise failed[0]
    return EXIT_OK


def cmd_derive(a: argparse.Namespace) -> int:
    """CLI entry (``memware derive``). Exit codes are the contract, see the module docstring."""
    try:
        return run(a)
    except ProviderConfigError as e:
        print(f"memware derive: {e}", file=sys.stderr)
        return EXIT_CONFIG
    except ProviderUnavailable as e:
        print(
            f"memware derive: {e} — nothing written, watermark not advanced; try again later",
            file=sys.stderr,
        )
        return EXIT_UNAVAILABLE
    except FileNotFoundError as e:
        print(f"memware derive: {e}", file=sys.stderr)
        return EXIT_CONFIG
    except Exception as e:
        print(f"memware derive failed: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_FAIL


def _positive_int(s: str) -> int:
    try:
        n = int(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {s!r}") from None
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {n}")
    return n


def add_arguments(sp: argparse.ArgumentParser) -> None:
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        help="write candidates and advance the watermark. Without it a run is a dry run: it "
        "still sends every excerpt to the provider and skips only the write (see --plan)",
    )
    mode.add_argument(
        "--plan",
        action="store_true",
        help="the no-network view: print every excerpt a run would send, the model calls and "
        "the destination, then stop — no provider call, no writes, works before `claude` or "
        "OPENAI_* is set up",
    )
    sp.add_argument(
        "--provider",
        choices=["claude-code", "openai"],
        help="claude-code (default; the Claude Code CLI on your subscription) or openai "
        "(any OpenAI-compatible endpoint via OPENAI_* env)",
    )
    sp.add_argument("--model", help="model for the provider (claude-code default: haiku)")
    sp.add_argument(
        "--effort",
        choices=EFFORT_LEVELS,
        help="claude-code only: the `claude --effort` level (default low); "
        "derive.effort or MEMWARE_DERIVE_EFFORT set it without the flag",
    )
    sp.add_argument(
        "--chunk",
        type=_positive_int,
        metavar="N",
        help="excerpts per model call (claude-code default 24, openai 8)",
    )
    sp.add_argument(
        "--since",
        type=int,
        metavar="TURN_ID",
        help="override the watermark; --since 0 re-derives from the beginning",
    )
    sp.add_argument("--state", metavar="FILE", help="watermark file (default: <db>.derive.json)")
    sp.add_argument("--max-sessions", type=int, default=MAX_SESSIONS, metavar="N")
    sp.add_argument(
        "--if-stale",
        type=float,
        metavar="HOURS",
        help="skip when the last run is younger than HOURS (safe from a session hook)",
    )
    sp.add_argument(
        "--auto",
        action="store_true",
        help="with --if-stale: also skip unless `memware config derive.auto true`",
    )
    sp.add_argument(
        "--quiet",
        action="store_true",
        help="print nothing on success or skip (with --plan: only the summary)",
    )
    sp.add_argument("--verbose", action="store_true", help="print every rejected excerpt")
