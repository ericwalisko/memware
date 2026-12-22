# Integrations

## Claude Code

The plugin's hooks call `memware` as a bare command, so install the CLI on your PATH
**as a tool** first (a plain `pip install` into a project/conda env usually leaves it off
the hook shell's PATH, and the hooks then silently do nothing):

```bash
uv tool install "memware[mcp]"    # or: pipx install "memware[mcp]"
memware --version                  # must resolve
```

Then add the plugin (the repository is its own marketplace):

```bash
claude plugin marketplace add ericwalisko/memware
claude plugin install memware@memware
```

Hooks (`hooks/hooks.json`):

| event | command | effect |
|---|---|---|
| `SessionStart` | `memware sync` (catch-up) + `memware backup --if-stale 20`, then `memware derive --apply --auto --if-stale 24` (a no-op until `memware config derive.auto true`), all backgrounded | indexes any session whose `SessionEnd` never ran, then a throttled backup — see note |
| `SessionStart` | `memware notice --from-hook`, in the foreground | until `memware setup` has asked about `derive` (setup last ran before 0.4.0 or never, and `derive.auto` is unset), shows one line under the session header saying so; reads only the config, and prints nothing once either is true, after a compaction, or when the config will not parse |
| `SessionStart` | `memware digest --from-hook`, in the foreground (5 s timeout) | injects a block of at most 1,200 characters: a line pointing at `recall`, this project's 5 most recent sessions (date and first prompt), and the beliefs whose subject names the project, each with the date it was recorded, less the stale ones ([below](#what-injection-leaves-out)); nothing for a project memware has no session for — see [the digest](#the-session-start-digest) |
| `SessionEnd`, `PreCompact` | `memware sync --harness claude-code --from-hook` | indexes the session's new turns from `transcript_path` |
| `UserPromptSubmit` (optional) | `memware context --from-hook` | injects the few beliefs whose subject the prompt names ([how](#which-beliefs-a-prompt-names)), each with the date it was recorded, less the stale ones ([below](#what-injection-leaves-out)) and those [already in context](#once-per-context), as `additionalContext`; with the [optional relevance filter](../README.md#optional-a-relevance-filter-for-prompt-time-injection) switched on, less what it judges irrelevant too; nothing on [a turn nobody typed](#turns-nobody-typed) |

`SessionEnd` runs when Claude Code exits cleanly, but some environments **force-kill** it (a worktree/pane manager may `SIGKILL` the process group on close), and a `SIGKILL` cannot run any hook. The `SessionStart` hook covers that: it runs a bare `memware sync` — which catches up the configured `backup.transcript_src` (default `~/.claude/projects`) — plus a throttled backup, **backgrounded** so it never delays startup. So the previous session is indexed at the next start even if its `SessionEnd` was skipped; the raw transcript is durable on disk regardless.

That catch-up and the backup run without the environment of the session they pick up, so a session started with `MEMWARE_NO_CAPTURE=1` is kept out another way. Every `--from-hook` entry that runs under the variable (`notice`, `digest`, `context`, `sync`) adds the payload's `transcript_path` to `<home>/no-capture.txt`, and every sync and backup skips what is listed. In payloads captured from Claude Code 2.1.268, `SessionStart`, `UserPromptSubmit` and `SessionEnd` all carry `transcript_path`, even with `--no-session-persistence` (the file is then never written); `PreCompact` did not fire in that probe. The start entries record the path before the first prompt. Recording prints nothing and never changes a hook's output. See [keeping-memory-clean.md](keeping-memory-clean.md#what-the-switch-cannot-do) for what it cannot catch.

memware's own `claude -p` (the one `memware derive` spawns on the Claude Code provider) loads these hooks too. It runs with `MEMWARE_HOOKS_OFF=1`, under which every hook entry above exits 0 and does nothing: no catch-up, backup or derive of its own, no notice, digest or injected beliefs in the extraction prompt, and no relevance-filter call. `MEMWARE_NO_CAPTURE=1` is set beside it for an older `memware` on the child's PATH. See [scheduling.md](scheduling.md#what-to-expect) for the restart loop this prevents.

A backgrounded hook's output reaches nobody, so the notice is a separate foreground entry. Claude Code shows its `systemMessage` to you, not to the model: someone who only uses the plugin never runs `memware stats` and would otherwise never learn that `derive` exists. It takes a few tens of milliseconds, and it exits 0 with no output if `memware` is missing from the hook's `PATH` or is too old to know `notice`.

The prompt-time hook injects **beliefs only**, capped by `-k`. Transcript
search is on demand through the MCP server. Add it at **user** scope so every
project sees it — the default (`local`) scopes the server to the one directory
you run the command in, and sessions in other projects won't find the tools:

```bash
claude mcp add -s user memware -- memware-mcp
claude mcp list        # confirm it's registered; tools load at the next session start
```

On a new machine, index existing transcripts once with `memware backfill` (defaults to
`~/.claude/projects`, idempotent); the plugin only captures sessions from then on.

Tools: `recall` (takes a list of phrasings — have the agent pass 3–5, including synonyms and the literal value it expects), `read_session`, `beliefs`, `remember`, `pending_reviews`.

Subagents: the plugin injects nothing into subagents. Claude Code fires `SubagentStart`, not
`SessionStart`, when it starts one, and the plugin has no `SubagentStart` hook, so the digest and
the notice never reach a subagent. The prompt hook prints nothing when its payload carries
`agent_id`, as every hook fired inside a subagent's does ([turns nobody typed](#turns-nobody-typed)).
Subagents can call the MCP tools. Their transcripts are synced with the parent session's.

### The session-start digest

The prompt hook injects nothing until the ledger has beliefs, so for most sessions the digest is
the first memware content the model sees. That matters because the model only recalls when it
chooses to. Run `memware digest` in a project directory to see the block the hook injects. Like
the notice, the hook exits 0 with no output if `memware` is missing from the hook's `PATH` or is
too old to know `digest`.

The digest is scoped by transcript path, with no search. Claude Code keeps a project's
transcripts in `~/.claude/projects/<the directory, every non-alphanumeric character a dash>/`
(under `$CLAUDE_CONFIG_DIR` when that is set), so only sessions from that directory count.
Inside a git repository the project is the whole repository: the primary checkout and every
live linked worktree, read from git's own files. The block lists the most recent sessions
(`-k`, default 5) and the current beliefs whose subject shares a whole word with the
directory name, the repository name, or the package name in `pyproject.toml`, `package.json` or
`Cargo.toml`, less what [injection leaves out](#what-injection-leaves-out), up to `--max-chars`
(default 1,200). The session that is starting is left out.
Nothing the digest reads counts as a recall.

Two limits:

- **Claude Code transcripts only.** Other harnesses have no per-project transcript layout, so
  sessions indexed from Hermes or with `--harness generic` never appear in the digest. They
  remain searchable through `recall`.
- **Removed worktrees drop out.** Git stops listing a worktree once it is removed, so sessions
  held only in a torn-down worktree leave the digest. `recall` still finds them.

### Which beliefs a prompt names

The prompt hook and Hermes `prefetch` inject a belief only when the prompt names its subject: the
subject and the prompt share two or more words, or one word that at most 10% of your indexed
conversation passages hold. A word you use everywhere does not name anything. In issue #47,
`any feedback to file about widget service?` also injected `config file location` and `export
job file retention`, because they share `file`. Over conversations that use `file` often and
`widget` rarely, only the two widget beliefs are injected now. A word the passage index does not hold
as written counts as rare, such as an id, a version or a path. Under 1,000 indexed passages the
share is not read, and one shared word is enough.

**Beliefs from another project.** The prompt hook also asks whether a belief belongs to the
project the session runs in. A belief derived in a Claude Code session outside the project (its
primary checkout and live worktrees) is left out when its subject shares exactly one word with the
prompt, that word is ordinary in this project (in more than 2% of its indexed passages), and none
of the subject's other words appears in any of them. A fact from one project then cannot ride
into an unrelated one on a word like `decision`. A word this project seldom uses is a deliberate
reference, so naming another app still brings its facts, and two shared words always do. Beliefs
a person stated or confirmed, Hermes sessions, untraceable sources and projects with fewer than
300 indexed passages are not judged. Hermes `prefetch` runs outside any project and does not
apply this test.

[relevance-calibration.md](relevance-calibration.md) has how the rule was chosen, what it cut on
one user's labeled prompts, and the relevance-filter threshold those labels recommend. Recall on
demand and the session-start digest do not use this rule.

The prompt hook injects at most `inject.k` beliefs per prompt: 6 unless you set it (`memware
config inject.k N`, from 1 to 20). `memware context -k N` overrides it for one call. The Hermes
provider keeps its own `prefetch_k` in `~/.hermes/memware.json`. The Claude Code plugin's `garden`
skill can tune `inject.k` together with the relevance filter's threshold and pool. With the
filter off it can still lower `inject.k`, from the pairs `memware injections` reads back from the
transcripts.

### Once per context

Claude Code keeps what the prompt hook prints in the conversation, so the hook prints each line
once. It reads the session's transcript (`transcript_path` in the hook's payload) for the blocks it
has printed since the last compaction and leaves those lines out. If nothing is new, it prints
nothing. After a compaction a line may be printed again, because the summary may have dropped it. A
belief with a new value or date is a new line.

A repeat is dropped after the cut to `inject.k`, so it leaves a shorter block and never makes room
for a lower-ranked belief. memware stores nothing for this. If the transcript cannot be read,
the line is printed. Only the last 32 MB are read, so a very long session can see a repeat. If you
rewind a conversation to before a line was printed, the line stays out until the next compaction;
`recall` still finds it. `memware context "<prompt>"` and Hermes `prefetch` do not apply this.

### What injection leaves out

Both blocks are unsolicited, so they carry only what is likely still true. A belief closes when a
later value supersedes it, and a snapshot is never superseded: a row count, the version a branch
was at, a PR's status each stay current in the ledger long after they are wrong. The prompt hook
and the digest leave out:

| reason | what (derived beliefs only, and only unambiguous ones) | example |
|---|---|---|
| `measurement` | a relation that is exactly progress, coverage or null rate; a count, total or "number of" over rows, records, tests, files, lines, commits, duplicates, accounts, users or downloads; a magnitude or a comma-grouped number of 1,000 or more beside one of those; an "N of M" over one, in the relation or as the subject's noun, or over a completion word ("backfilled"); not when the relation says it must hold ("must pass", "at least") | `memware test suite test count: 91 tests`, `appointment rows eligible and exported: 2,454 of 10,346` |
| `moving_version` | a version string the subject or relation calls current, latest, built, installed, deployed, released or on main | `memware main branch current version: 0.4.0` |
| `status` | a relation that is exactly status, state or progress, whose value is a status word (open, merged, review, blocked, failing, connected, …) or whose subject names an instance (`#12`, `t_cd03d14d`, or ending in run, scan, build, job, PR, issue or card); a relation ending in status, whose value is a status word or where an instance id (`#31`, `t_…`) is named; a relation that names one finding or defect (known issue, open issue, must-fix issue, should-fix issue, blocker), never a plural, unless the value points at where it is tracked, states a by-design limitation, a workaround or a won't-fix, or says where it was fixed | `card t_cd03d14d status: review`, `memware PR #31 ci status: green`, `memware known issue: …` |
| `contradicted` | inside a project: a belief about a package's own version that differs from the version that package declares | `built memware wheel version: 0.5.0` in a 0.6.1 checkout |
| `older_version` | the same: a belief naming an older version beside the package's name | `memware 0.4.0 known issue: …` |

**Precision over recall.** Hiding a durable fact silently removes something you relied on; a
stale belief that slips through is how memware behaved before, and `memware beliefs retract ID`
removes it. So these rules catch only what is unambiguous, and a qualifier, checked before every
rule, means durable: slo, sla, target, threshold, budget, commitment, fail under, min, max, limit,
default, initial, final, required, desired, every, schedule, retention, pin, check, and their like,
as any word of the relation or a whole word of the subject (`api p99 latency slo: 200ms`, `ci
status check: required`, `required ci coverage: 90%`, `nightly backup cron runs every: 6 hours`,
`export job scheduled row count: 4,200 rows`). An identifier in the subject is a name:
`scheduled_export` is an export, not a schedule. One that names a setting still counts: its last
part is the qualifier (`export-schedule`, `ruff-pin`), it holds a bound (`min_coverage`), or it
joins a qualifier to what would be measured (`max_rows`, `page_size`). A compound "… state" is a
design term (`sync indicator error state: red`), and a finding that points at its tracker,
states a by-design limitation or a won't-fix, or says where it was fixed stays (`memware open
issue: tracked at github.com/…`, `memware digest known issue: fixed in 0.5.0`). A plural
finding relation is a list or a class, never one finding: it holds rules (`kanban board blockers:
a card with an unfinished blocker link stays out of the ready lane`) as often as open defects.
Other phrasings (`open bug`, `must-fix finding`) are not finding relations: a rule that reads
only the relation would hide the history and definitions written under them too (`Heartbleed
bug: CVE-2014-0160, …`), so a form is added only from a stale belief seen on a real ledger.
Anything else in doubt is durable too: `main branch python version: 3.12`, `feature flag
dark_mode state: enabled`, `rollout percentage: 10%`. The fuzzy judgment belongs to derive's
prompt, which sees the excerpt; this sees only a triple. `tests/data/volatility_cases.jsonl` is
the labeled corpus the rules are held to: no durable case may be left out, and the volatile cases
they miss (`api p95 latency: 340ms`, `memware sync at 50k turns latency: 3.7 s`, …) are listed
there, marked.

To see why one belief is or is not injected, `memware beliefs --explain ID` prints its class or
durable, the test that decided it (with the qualifier and the field it came from, for a veto),
each exemption and the manifest check, and `injected : yes` or `no`. `memware beliefs --explain
--subject S --relation R --value V` judges a triple that is not in the ledger, with no store.

The manifest is `pyproject.toml` (`project.version`, a hatch `[tool.hatch.version] path` holding
`__version__`, or poetry), `package.json` or `Cargo.toml`, read from the root of the project the
hook's `cwd` is in; a monorepo's nested packages are not read. A belief is checked only against
the version declared by the package its subject names, never another package's. A version a build tool
computes (a `dynamic` version with no file to read, setuptools-scm) and a `0.0.0` placeholder
are never checked against. The classification is regex and word lists: no model call and no
network, because the prompt hook runs it on every prompt.

A person stating a fact is a decision to keep it. A belief whose reliability is above derive's
0.5, or whose source is not a `memware:session/` pointer (`remember`, `memware assert`), is
never left out. Neither is a derived belief a person has confirmed: asserting the same value
again, through `memware assert` or `remember`, or approving it in `memware review`, records a
confirmation beside it (the belief row keeps its session source), and from then on it is
injected. That is how to keep a fact the gate left out.

`memware config inject.volatile_days N` injects a `measurement`, `moving_version` or `status`
belief while it is younger than N days. The default is 0, never: the reported version belief
was one day old and already wrong. A `contradicted` or `older_version` belief is left out
whatever its age.

Nothing is hidden. `memware beliefs`, `recall` and the MCP tools still return these beliefs,
each with its date and `volatile` naming its class. `memware beliefs --stale` lists what is left
out and why, `memware beliefs retract --stale` (a dry run until `--apply`) retracts it, and
`memware stats` counts it by reason. The session-start notice tells an upgrading user once how
many beliefs are no longer injected; the store records that it did.

The Hermes provider's `prefetch` applies the class rule and the window through each hit's
`volatile` mark. It has no project directory, so the manifest rules do not apply there.

The [relevance filter](../README.md#optional-a-relevance-filter-for-prompt-time-injection) is
off by default. When `relevance.mode` is `filter`, it also leaves out candidates that TypeSafe's
classifier judges irrelevant to the prompt. It works on what the gate admitted, widened to
`relevance.pool` candidates, and never adds a belief the gate left out. Both the prompt hook and
`prefetch` read the switch from memware's own config. In `shadow` mode it logs its judgments and
leaves injection unchanged. A turn nobody typed and a session memware keeps out of the store are
never sent, and a turn nobody typed gets nothing in any mode.

### Turns nobody typed

Some turns reach the prompt hook although no person typed them. Nobody asked anything on such a
turn, so the beliefs that share its words are noise. On 2026-09-24 one session got 17 of them
across 3 such turns, none relevant. The prompt hook injects nothing on:

- **a background task's notification**, which Claude Code submits as a prompt starting
  `<task-notification>`;
- **a message from another session**, such as a subagent's report, which Claude Code submits as a
  prompt starting `Another Claude session sent a message:` and an `<agent-message>` or
  `<cross-session-message>` tag, or, when it arrives mid-turn, with the tag itself and its `from=`;
- **a hook fired inside a subagent**, whose payload carries `agent_id`.

This holds whatever `relevance.mode` says, and no request is made for any of them. A prompt a person
typed gets exactly the bytes it got before; `tests/test_relevance.py` pins them against output
captured from origin/main. Only the exact start of a notification counts: a typed prompt that
quotes one later in its text, or starts `[IMPORTANT: Watch out…`, is still typed. Whitespace, a
byte order mark or a zero-width character in front of a notification does not hide it. The test
is `memware.relevance.typed`.

One caveat, on `agent_id`. Claude Code's hooks reference does not say whether a prompt a person
types into a subagent's or a fork's transcript fires `UserPromptSubmit`. If it does and the
payload carries `agent_id`, that turn gets no injected facts. `recall` still works there, so this
is one turn without the extra, not a fact hidden for good.

The Hermes provider's `prefetch` applies the same rule. Hermes's gateway runs a turn on the notice
it writes when a background process exits, matches a watch pattern or reports a heartbeat, when
an async delegation finishes, and when a CLI session is handed off to a channel. Each notice
starts with text Hermes writes verbatim, and `prefetch` returns nothing for it:

- `[IMPORTANT: Background process ` (a process exited or matched a watch pattern);
- `[IMPORTANT: N background processes completed` or `[IMPORTANT: N background subagent
  delegations completed` (a batch);
- `[IMPORTANT: Watch patterns disabled for process `, `[IMPORTANT: Watch-pattern notifications
  resumed` or `[IMPORTANT: Watch-pattern overflow`;
- `[Background process … heartbeat `;
- `[ASYNC DELEGATION ` (complete, batch complete, task failed);
- `[Session was just handed off from CLI `.

Hermes passes a provider only the turn's text, so the start of the text is all there is to go on.
Two kinds of turn are left alone. In a shared multi-user session Hermes puts the sender's name
first (`[name] …`), so a notice there is not recognised and gets what a typed turn gets. A notice
a plugin writes is not recognised either. Hermes's subagents (`delegate_task`) run without the
memory provider, so `prefetch` never runs inside one.

## Hermes Agent

`integrations/hermes/memware/` is a memory-provider plugin implementing
[Hermes Agent](https://github.com/NousResearch/hermes-agent)'s `MemoryProvider`
ABC: prompt-time belief `prefetch`, non-blocking `sync_turn` capture, session
flush, built-in-memory mirroring, and four tools for iterative recall. Install by
copying it to `$HERMES_HOME/plugins/memware/` and running `hermes memory setup`.
Both plugins share one store by default, so Claude Code and Hermes remember the
same things.

The plugin's `plugin.yaml` declares memware as a Python dependency
(`python_dependencies: ["memware>=X.Y.Z"]`, the release the copy came from). Hermes' package
manager installs a dependency like this into Hermes' own venv at setup, for every enabled
plugin and for the provider `memory.provider` names. It installs it again in every venv it
rebuilds afterwards: `hermes update`, `hermes pm install`, and a desktop-app update. It keeps
the version already in its lock as long as the floor is met, so a Hermes install moves to a new
memware release only when a plugin copy with a higher floor arrives, followed by
`hermes pm install`. Two things do not survive a rebuild: a memware installed into Hermes' venv
by hand, and a plugin copy with no declaration. On 2026-09-24 a Hermes update rebuilt the venv
and the provider reported unavailable until memware was reinstalled. `hermes pm repair` does not
help here. It rebuilds the package set Hermes recorded, so it cannot add a declaration Hermes
has not seen. RELEASING.md's Deploy section has the full update for one Mac.

`integrations/hermes/upstream/` stages the same provider packaged as
hermes-agent's own `plugins/memory/<name>/` tree, for contributing it in-tree so
`hermes memory setup` lists memware on a clean install with no manual copy. It
is prepared, not submitted — see that directory's README for what is still open
and `docs/upstream-hermes-pr.md` for the draft PR text.

## Any other harness

Export sessions as message JSONL (`role`, `content`, `timestamp`, optional
`session`) and run `memware sync <dir> --harness generic`. Add a parser under
`memware/ingest/` for a native format — it is one generator function.

## Review channel

Contested supersessions are published through a `ReviewBackend`:

- `memware review sync` — JSONL outbox/inbox under `~/.memware/`
- `memware review sync --url https://your.host/memware --token …` — HTTP:
  `POST /reviews`, `GET /decisions`

Implement either side in whatever tool you use to make decisions.
