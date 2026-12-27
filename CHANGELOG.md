# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Upgrade notes
- **The first open after upgrading rebuilds the `turn` table** (schema version 4). Every row keeps
  its id. While it runs it needs free disk space of about 1.2 times the store's size, and as much as
  the store again for the snapshot it takes first if your backup folder is on the same disk. The
  store file is about 1.4 times as large afterwards, and new turns use that space. A 200 MB test
  store took about a second. Run `memware stats` once after upgrading, so that it is not left to
  the prompt hook, which has 10 seconds.
- **Turns already given a reused id cannot be detected.** If `derive` may have skipped some,
  `memware derive --since 0 --apply` reads from the start. A capped run prints the `--since N`
  that reads on, so repeat with it until a run is not capped.

### Fixed
- **A deleted turn's id is no longer issued to a new turn.** After deleting the newest turns,
  `derive` could skip the next ones as already read, and a belief's `/turn/<id>` citation could
  resolve to other text. A citation of a rewritten transcript's old turns now dangles (`memware
  stats` counts it) instead of resolving to whatever took the id.
- **`restore` takes the derive watermark back with the store.** Each snapshot now has a
  `.derive.json` beside it. For a snapshot without one, `derive` reads again from the highest turn
  its beliefs cite. `restore` refuses while a derive runs. A `--state` file of your own is not
  touched. If the store was replaced and a later step fails, it says so and names the safety copy.
- **`memware restore --latest` works.** The README, the backup guide, the man page and memware's
  own messages name it, but the option did not exist. It is what plain `memware restore` does.
- **A failed snapshot is no longer published as a backup.** `backup` writes to a temp file, checks
  it, then renames it to `memware-<stamp>.db`; a failure removes the temp file. `restore` refuses
  an empty or broken file and leaves the store as it was. An empty `memware-*.db` an older version
  left is no longer a snapshot: `backup --if-stale` does not count it as fresh, `restore` does not
  pick it, and retention does not keep it in place of a good one. `nuke` and `scan --backups` also
  cover the temp file a killed process leaves, and the next backup clears one that is a day old. A
  search index with damaged entries does not stop a backup: it is rebuilt in the copy.
- **`restore` no longer leaves recent commits out of its safety copy.** It copied the main
  database file and then deleted the write-ahead log, so rows committed but not yet checkpointed
  were lost. The copy is now made by SQLite, through the log.
- `restore` writes the snapshot into the store through SQLite instead of copying over the file, so
  a client that has the store open is not left on a deleted log. It gives up on a store that stays
  locked for 60 seconds, no longer overwrites a safety copy made in the same second, and replaces a
  store too damaged to read only once the new one is complete.
- **A failed model call no longer counts as a successful `memware derive` run.** A network
  error, HTTP 500 or unusable reply was retried once and then treated as an empty answer: the
  run exited 0 and the watermark moved past excerpts that were never read. Such a run now
  exits 1 and records `last_failure`. With `--apply` it keeps what was read before the failed
  call and stops the watermark just before the first unread turn. Turns already skipped this
  way are not found again on their own: `memware derive --apply --since <turn id>` re-reads them.
- **`derive` no longer takes a quoted checkbox for an empty answer.** A reply in prose with
  `- [ ] run the tests` or `items[]` in it counted as "nothing found", so its excerpts were passed
  unread.
  It now fails the call like any other unusable reply. A plain `[]` still counts.
- A `derive --since` run that fails no longer files facts its suggested retry reads again, which
  could open the same review twice.

## [0.12.0] - 2026-12-22

### Upgrade notes
- **If `derive` had stalled, it catches up over several runs,** 60 sessions at a time. `memware
  stats` shows "turns not yet derived" falling after each. `memware derive --apply` runs the next
  one now.
- **Upgrade every `memware` on your PATH together.** The restart-loop fix below works through the
  `memware` that derive's child session finds, and an older one ignores it.
- **The Claude Code plugin's `garden` skill needs this release's `memware`.** Update both the CLI
  and the plugin; RELEASING.md has the deploy steps.

### Added
- **`garden` measures injection with the relevance filter off.** Claude Code records what the
  prompt hook adds to each prompt in the session transcript. The new `memware injections` reads
  it back: each injected fact, paired with the prompt a person typed and matched to its belief
  (superseded and retracted ones included). It writes nothing, reads interactive sessions only
  (headless entrypoints are skipped, as `derive` skips them), and leaves out what memware keeps
  out of its store. Counts by default; `--jsonl` prints one line per fact, with its text.
  - **The garden skill reads both sources.** Prompts the filter never scored come from the
    transcripts and are labeled like any other pair; a prompt in the relevance log is read from
    the log. `health` reports a `transcripts` block, and `score` a `sources` split.
  - **With the filter off,** a cycle measures memware's own picks, lists the beliefs that keep
    arriving as noise, and can propose a lower `inject.k` (`replay_k`: the same objective,
    held-out check and damping, on one axis, downward only). It never proposes a threshold or
    pool from these pairs, which carry no score, and says so; shadow mode stays how to tune
    those.
  - A message sent while the agent was working is paired with itself, not with the prompt that
    began the turn. A block that may have lost a repeated line (see below) is labeled but not
    used to replay a smaller `k`, because its ranks have closed up.
  - The skill now needs a `memware` with `injections`; with an older one, `health` reports
    `transcripts.read: false` and the cycle runs on the log alone, as before.

### Changed
- **The prompt hook prints each belief once per context.** Claude Code keeps a hook's output in the
  conversation, so a repeat told the model nothing new. The hook now reads the session's transcript
  and leaves out lines it has printed since the last compaction. Nothing is stored, and there is
  no setting. See [once per context](docs/integrations.md#once-per-context).
- **The prompt hook injects nothing on another session's message.** Claude Code submits a
  subagent's report, or a message sent between sessions, as a prompt. Nobody typed it, so it is now
  treated like a background task's notification, whether it opens a turn or arrives during one.
- **`memware derive` on the Claude Code provider now passes `--effort low`.** Claude Haiku 5.5,
  what `--model haiku` runs from Claude Code 2.1.293, thinks adaptively and no longer stops at
  `MAX_THINKING_TOKENS=0`; without the flag a spawn ran at your Claude Code account's default
  effort. On one 24-excerpt batch (three runs each) it wrote about 37% fewer output tokens
  (13.5k against 21.4k) in about a third less time, and the groundedness gate admitted as many
  facts. Set another level with `memware derive --effort <level>`, `memware config
  derive.effort <level>` or `MEMWARE_DERIVE_EFFORT`. A `claude` that does not list `--effort`
  is spawned without it. `MAX_THINKING_TOKENS=0` stays for older models.
- **The prompt hook and the digest leave out more stale beliefs.** Each class reads a few more
  shapes that only ever describe a snapshot:
  - **Status:** paused, on hold, to do and code review count as status words.
  - **Measurement:** a percentage under a rate that observes (`fill rate | 99.8%`, an error or
    failure rate, a cache's hit rate…) counts, and a rate someone sets (`tax rate`, `dropout rate`) does not. A
    count written as a word counts too (`blocked cards | six`).
  - **Contradicted:** inside a project, a belief about the package's own version counts with a
    note in parentheses after the version, with an install location before the version noun
    (`uv tool version`), or with a place after it (`version in hermes pypi`). Another tool's
    version (`uv version`, `ruff in memware`, `version for python`), a dated one (`version at
    launch`) and a requirement (`0.5.0 (minimum …)`) are never compared.

  Nothing already stored is retracted: a left-out belief stays in `memware beliefs`, recall and
  the MCP tools, marked. `memware beliefs --stale` lists what your store now leaves out. `derive`
  uses the same status and measurement rules, so it no longer files new facts of those shapes.

### Fixed
- **`memware derive` no longer restarts itself through its own `claude -p`.** The child
  derive spawns loads your plugins, memware's among them. Its session-start hook ran
  `memware derive --auto --if-stale 24`, and a run refused on a usage limit saved no state,
  so once the parent released its lock the child's derive found the store still stale,
  spawned a child of its own, and so on: one spawn every few seconds until the limit lifted.
  With the relevance filter on, the child's prompt hook also sent every batch to the
  filter's endpoint; one such chain sent the same batch 7,424 times in a day. Two
  independent guards, either of which stops the chain:
  - The child runs with `MEMWARE_HOOKS_OFF=1` (new): every hook-shaped invocation
    (`--from-hook`, `--auto`, `--if-stale`, the bare catch-up `sync`) exits 0 and does
    nothing, so the child starts no derive, sync or backup, injects no context into the
    extraction prompt and calls no relevance filter. `MEMWARE_NO_CAPTURE=1` is set beside
    it, so an older `memware` on the child's PATH still keeps it out of the store and off the
    filter. A command a person types is unaffected.
  - A failed `--apply` run records `last_failure` and `last_error` (the error's class only)
    in the state file, and a run with `--if-stale` waits an hour after one (never longer
    than its own `--if-stale` window). Watermark, `runs` and `last_run` are untouched; a
    success clears the record. A config error (no `claude`, a bad setting) is not recorded:
    it costs nothing to repeat. `memware stats` shows "derive last failure", and its
    `--json` gains `last_failure`, `last_failure_age_hours` and `last_error`.
- **`current pull request | #18` and `current merge request | !7` are now stale, as `current pr`
  already was.** The qualifier `request` vetoed them as settings before the pointer rule ran, so
  the spelled-out forms the 0.11.0 notes promise never took effect, and a merge request named
  `!7` was never recognised at all. `request` no longer counts as a qualifier inside "pull
  request" and "merge request" (it still does in `request timeout` or `max open requests`), and a
  value of `!N` counts as naming the one in flight. `memware beliefs --explain` names the rule.
- **The prompt hook no longer injects a belief from another project's world on one ordinary
  word.** The subject rule lets one shared word through when it reads as rare across all your
  conversations, and an ordinary word the index stores as a stem ("decision") always reads as
  rare. So a fact derived in one project could reach a prompt in an unrelated one, whatever it
  was about. A belief derived in a Claude Code session outside the current project is now left
  out when its subject shares exactly one word with the prompt, that word is ordinary here (in
  more than 2% of this project's indexed passages), and none of the subject's other words appears
  in any of them. A word this project seldom uses still carries a belief from elsewhere ("the
  digware app", asked from another repository), and two shared words always do. Beliefs from
  this project or a live worktree of it, beliefs a person stated or confirmed, Hermes sessions,
  untraceable sources and projects with fewer than 300 indexed passages keep today's behaviour.
  Hermes `prefetch`, the digest, recall and the MCP tools are unchanged. See
  [docs/relevance-calibration.md](docs/relevance-calibration.md#beliefs-from-another-project).
- **A `derive` backlog no longer loses sessions.** A run reads at most 60 sessions
  (`--max-sessions`), but it moved the watermark to the newest turn in the store, so the sessions
  past the cap were never read. A capped run now stops where the next one starts.
- **A model reply that mentions a usage or rate limit no longer aborts `memware derive`.** The
  check for a usage-limit notice also read a successful reply, so one fact about rate limits in
  the batch stopped the run, saved nothing, and stopped the next run at the same place. Only
  stderr, or the output of a call that failed, is read as a notice now.

## [0.11.0] - 2026-10-01

### Upgrade notes
- **Your store is tightened to 0600, and the memware home to 0700, on the next command that opens
  it.** This is automatic and needs nothing from you. Check it with `ls -la ~/.memware`. A
  directory you named with `MEMWARE_DB` or `backup.dest` is left alone. Windows has no file
  modes; see the README's Windows section.
- **`memware stats` has a new reason under "beliefs left out of injection": `instruction`.** It
  counts beliefs that read as an order to the agent rather than a fact. Each stays in the ledger
  and in recall; it is only kept out of injection. `memware beliefs --stale` lists them. A store
  that held such a belief before this release shows a non-zero count the first time.
- **The Claude Code plugin changes with this release** (the `SessionEnd` fix below). Run
  `claude plugin marketplace update memware` and `claude plugin update memware@memware`;
  RELEASING.md has the full deploy steps.
- **The Claude Code plugin's prompt hook no longer passes `-k 6`.** It reads the new `inject.k`
  setting instead, which defaults to the same 6, so nothing changes unless you set it. The plugin
  also ships a `garden` skill (`/memware:garden`).
- **With the relevance filter on, the log trims itself.** The first logged prompt after upgrading
  strips the prompt and fact text from `relevance-log.jsonl` lines older than 30 days and deletes
  lines older than 180 (`relevance.log_text_days`, `relevance.log_days`). Copy the file first if
  you want the old text.

### Added
- **`inject.k` sets how many beliefs the prompt hook injects per prompt** (default 6, 1 to 20).
  The Claude Code plugin's hook passed `-k 6`, so the cap could only change by editing an
  installed plugin. The hook now omits `-k`, and `memware context` reads `inject.k` when it isn't
  given. `memware config inject.k` refuses anything outside 1 to 20. The Hermes provider keeps
  its own `prefetch_k`.
- **A `garden` skill in the Claude Code plugin (`/memware:garden`) measures and tunes what the
  prompt hook injects, then tends the belief ledger.** The 0.10.0 calibration was a one-off, and
  it only labeled facts memware's own subject rule picked. Nothing checked the facts the relevance
  filter adds from lower in the pool, or the candidates it passes over. On one user's 204 prompts
  where the filter added a fact, three blind passes labeled 1,781 pairs. The added facts were 35%
  relevant, about the same as the picks the filter kept (37%). The picks it dropped were 1%
  relevant. With the filter, the block went from 147 relevant facts in 1,224 to 334 in 925.
  Facts scored 0.2–0.3 were almost all noise, which is why that ledger's threshold moved to 0.3.
  A second cycle measured misses for the first time: of 221 candidates the filter passed over, 8
  were relevant.
  - **Measuring:** `skills/garden/garden.py` (standard library only) reports the filter's health
    from its logs: fallbacks, latency, cost, block size and cap-bound prompts. It samples blind
    labeling batches, including candidates the filter passed over, so misses are measured too.
    It turns two labeling passes, plus a third on their disagreements, into verdicts.
  - **Tuning:** the log keeps the filter's score for every candidate in the pool, so past
    prompts can be replayed under any threshold, `k` and pool up to the logged size. The report
    searches that grid for the least noise that keeps at least 99% of the relevant facts the
    current settings inject. It chooses on older prompts and moves only if the newest cycle's
    held-out prompts agree, and then only as far as the smallest step that improves. Several
    settings can move in one cycle. On synthetic scores it reaches the optimum in five cycles.
    Once nothing else moves, it proposes a pool 10 wider for one cycle when the deepest logged
    ranks still hold relevant facts. The timeout rises above a 2% timeout rate. The filter goes
    back to `shadow` when it stops beating memware's own picks.
  - **Where it writes:** verdicts (pair ids only) and one line of numbers per cycle go to
    `<home>/labels/garden/`, so `memware nuke` removes them and the next cycle labels only new
    pairs. It never prints a prompt or a fact. The batches that hold them are owner-only and
    deleted after scoring.
  - **Gardening the ledger:** the skill proposes a fix for each belief shown at least 5 times
    and at least 80% noise, such as a sharper subject, a retraction, or keeping it. It reviews
    stale, orphaned and contested beliefs, and every fourth cycle it looks for duplicates,
    contradictions and subjects that will misfire. It changes nothing without the user's yes.
- **`python -m memware` runs the CLI,** the same entry point as the `memware` script. It used to
  fail with `No module named memware.__main__`. `python -m memware.cli` still works.
- **memware runs on native Windows.** CI now runs the whole suite on Windows beside Ubuntu and
  macOS, on Python 3.11-3.13, and the README has a Windows section (install, where things live,
  known limits). On Windows the capture lock uses
  `msvcrt.locking`, the `derive` run lock probes a live process without terminating it, pipes are
  read and written as UTF-8, transcript directories match regardless of case, and
  `derive --provider claude-code` refuses an npm `claude.cmd`, because a batch file would pass
  transcript text through `cmd.exe`; it needs the native `claude.exe` or `--provider openai`.

### Changed
- **The relevance log keeps prompt text for 30 days, not forever.** With the relevance filter in
  `shadow` or `filter` mode, `relevance-log.jsonl` gained one line per candidate per prompt, each
  with the prompt's text, and nothing ever removed one. One user's log reached 15 MB in six days.
  Now, at most once a day, the next logged prompt strips `prompt` and `fact` from lines older
  than `relevance.log_text_days` (30) and deletes lines older than `relevance.log_days` (180),
  and a line that will not parse. A stripped line keeps its scores and ids, so labeled pairs can
  still be replayed. Both settings take 1 to 3650 days. `memware nuke` removes the trim's stamp
  file too.
- `memware.cli` is now a package with one module per command (`memware.cli.recall`,
  `memware.cli.prune`, ...). Behaviour, `--help` text and the `memware = memware.cli:main` entry
  point are unchanged; `tests/test_cli_help.py` pins every command's `--help` byte for byte.

### Security
- **Hardening from a security review; [docs/security.md](docs/security.md) has the threat model.**
  - The store, its write-ahead log, snapshots, a restored store, transcript mirror copies,
    `config.json` and the review outbox are created 0600. Directories memware creates are 0700.
    An existing store is tightened to 0600 on its next open, and the memware home to 0700 when
    the store is in it. A directory you named with `MEMWARE_DB` or `backup.dest` is left alone.
  - The injection gate leaves out a belief that reads as an order to the agent rather than a
    fact, whoever wrote it. `memware derive` no longer files one. Such a belief stays in the
    ledger and recall, marked `volatile: "instruction"`, and `memware stats` counts it. Each
    injected line is rendered as one line of plain text.
  - The MCP tools bound their arguments: at most 16 recall phrasings, `k` within 1–50, a
    `read_session` window within 0–50, and a `remember` `valid_from` that must be a real ISO-8601
    time, not in the future.
  - Keywords longer than 128 characters are left out of search queries.
  - `memware prune` redaction now finds a secret in a belief in its decomposed, fullwidth or
    percent-encoded form, or with an invisible character inside it. Its six-character minimum
    counts visible characters.

### Fixed
- **The relevance log and usage log are created 0600, like the store.** Both were opened with a
  plain append and created 0644, so other local accounts could read prompt text whenever the
  home directory was not 0700. Each write
  now creates the file 0600, and a log written before this release is tightened on its next write.
- The staleness gate now leaves out three point-in-time readings it called durable: a count of
  cards, tickets, issues or PRs (`open card count | 305`, `blocked cards | 3`); a "current" PR,
  issue, ticket or card that names the one in flight (`current pr | PR #18`) or a branch in use;
  and the state of a checkout, worktree or clone that reads as a working tree (`state | dirty and
  8 behind, 39 files modified`). Targets, limits, configured states and policies stay durable
  (`max open cards | 50`, `feature flag | state | enabled by default`). `memware beliefs --explain`
  names the rule that fired.
- **The plugin's `SessionEnd` sync now receives the hook payload.** It was backgrounded with
  `nohup … &`, and a POSIX shell points a backgrounded command's stdin at `/dev/null`, so the sync
  read `{}` and printed "nothing to sync"; the session was indexed only by the next `SessionStart`
  catch-up. The entry now saves the hook's stdin on fd 3 and hands it back to the sync
  (`exec 3<&0; nohup memware sync … <&3 3<&- … &`), which works in `sh` and in Git Bash alike.

## [0.10.0] - 2026-09-26

### Fixed
- **A belief matched only on a word common in your own conversations is no longer injected
  (#47).** The prompt hook injected any belief whose subject shared one word with the prompt.
  `any feedback to file about widget service?` also injected `config file location` and `export
  job file retention`, because they share `file`. On one user's 198 labeled prompts, 88% of
  injected facts matched on exactly one subject word, and 916 of the 1,029 scored were noise. Now
  a belief is injected unsolicited only if its subject and the prompt share two or more words, or
  one word that at most 10% of the indexed conversation passages hold. A word the index does not
  hold as written, such as an id, a version or a path, counts as rare. On those labels the rule
  kept every relevant belief and cut 30.3% of the noise. It applies to the prompt hook, Hermes
  `prefetch` and `memware eval`. Recall and the session-start digest are unchanged. A store with
  fewer than 1,000 indexed passages keeps the old behaviour: a share read from so few passages
  cannot be trusted. The word shares are read through an `fts5vocab` table in the temp schema,
  which works on a read-only connection. Each store object caches them until the database
  changes. On a 50,000-turn synthetic store the hook's median time rose by 2.7 ms, and by 9.0 ms
  on a prompt that forced five lookups of words in 69–96% of passages.
  `memware.index.subject_passes(store, prompt, subject)` answers for one pair. The index stores
  porter stems and a word is looked up as written, so a word the stemmer changes (`service` is
  indexed as `servic`) counts as rare; that is how the rule was measured. The new
  [docs/relevance-calibration.md](docs/relevance-calibration.md) gives the method and the
  aggregate numbers, and recommends relevance-filter threshold 0.2 (the default stays 0.5).
- **Hermes keeps memware across a venv rebuild.** The Hermes plugin declared no Python
  dependency, so Hermes' package manager left memware out of every venv it built. The venv had
  memware only because someone installed it by hand, and a rebuild dropped it. On 2026-09-24 a
  desktop-app update rebuilt the venv, and the provider reported unavailable until memware was
  reinstalled by hand. `integrations/hermes/memware/plugin.yaml` now carries
  `python_dependencies: ["memware>=0.9.0"]`. Hermes installs it from PyPI at `hermes memory
  setup` and puts it back in every venv it builds later (`hermes update`, `hermes pm install`, a
  desktop-app update). This was verified against Hermes 0.21.4+3643 in a scratch Hermes home.
  Each release raises the floor to its own version, and `tests/test_plugin_manifest.py` fails CI
  when the two differ, because Hermes keeps the memware version already in its lock while the
  floor is met.
- **Nothing is injected on a turn nobody typed.** The prompt hook injected facts on turns no
  person typed: on 2026-09-24 it put 17 facts into 3 such turns of one session, none of them
  relevant. Those turns are a background task's `<task-notification>`, which Claude Code submits
  as a prompt, and a hook fired inside a subagent, whose payload carries `agent_id`. Only
  `relevance.mode filter` skipped them. Now `memware context --from-hook` prints nothing on
  either in every mode, the default included, and shadow mode matches. The Hermes provider's
  `prefetch` does the same for the notices Hermes's gateway runs a turn on: a background process
  that exited, matched a watch pattern or sent a heartbeat, a finished async delegation, and a
  CLI session handed off to a channel (`[IMPORTANT: Background process …`, `[ASYNC DELEGATION …`,
  `[Session was just handed off from CLI …`). A prompt a person typed gets byte-identical output;
  `tests/test_relevance.py` pins it against origin/main's. The rule is
  `memware.relevance.typed`. Only the exact start of a notice counts, so a typed
  `[IMPORTANT: Watch out…` still gets its facts, and a byte order mark or a zero-width character
  in front of a notice does not hide it. See
  [turns nobody typed](docs/integrations.md#turns-nobody-typed).

### Changed
- **`memware nuke` removes `<home>/labels/`.** Prompts labeled to calibrate injection live there,
  and they hold the text of prompts. Nuke deletes the directory and everything in it, and lists
  it before asking for the phrase. A symlink at that path is removed and not followed.
- **RELEASING.md has a Deploy section.** Publishing never updated the copies of memware running
  on the maintainer's Mac, and the Hermes plugin copy sat three releases behind. "Cutting a
  release" now ends with a Deploy step that updates each of those copies and checks it: the uv
  tool CLI, the Claude Code plugin, the Hermes plugin copy, the Hermes gateway's venv, and the
  gateway restart. It also covers what to do after a Hermes desktop-app update.
- **A plural finding relation is never a status.** 0.9.0 left out a belief whose relation named
  a finding (`known issue`, `open issue`, `must-fix issue`, `should-fix issue`, `blocker`) and
  their plurals. A plural is a list or a class, and blind holdouts found it holding rules as
  often as defects: `kanban board | blockers | a card with an unfinished blocker link stays out
  of the ready lane`, `hermes plugin PRs | should-fix issues | fixed in the same PR when under
  about 20 lines`. Only the singular forms count now. A value that says where a finding was fixed
  (`fixed in 0.5.0`, `resolved by #40`, but not `not yet fixed`) or that it will not be fixed
  (`won't fix`, `not a bug`, `working as intended`) keeps the belief durable, as a tracker
  pointer or a by-design limitation already did. `beliefs --explain` names the finding rule when
  it declines a belief this way, and says why, where it said "no rule fired". Both changes only
  narrow the rule: nothing 0.9.0 injected is left out now. Other phrasings are not added: `open
  bug` and `must-fix finding` came from synthetic holdout probes, not from a stale belief on a
  real ledger, and a rule that reads only the relation would also hide the history and
  definitions written under them (`Heartbleed | bug | CVE-2014-0160, …`). They stay in the
  labeled corpus as marked misses. The corpus grows from 160 to 181 cases, with no durable case
  left out; 0.9.0 left out 4 of them.

## [0.9.0] - 2026-09-24

### Added
- **`memware beliefs --explain ID` says why a belief is, or is not, injected (#43).** `--stale`
  explained what injection leaves out, but nothing explained what it lets in, so a stale belief
  still reaching every prompt could only be diagnosed by driving the classifier's private
  predicates by hand. `--explain` prints the class or `durable`, the test that decided it (the
  rule that fired, or the check each class failed), the qualifier behind a veto and whether it
  came from the subject or the relation, each exemption (reliability above 0.5, a source that is
  not a `memware:session/` pointer, a confirmation), the manifest check and the
  `inject.volatile_days` window, and `injected : yes` or `no`; `--json` too. `--explain
  --subject S --relation R --value V` judges a triple that is not in the ledger and opens no
  store. It reads the store through a handle SQLite refuses to write through. `--stale`, the
  prompt hook, the digest and `--explain` all read one function, `Gate.explain`, and derive's
  gate reads the same classification, so they cannot disagree.

### Fixed
- **An incidental word no longer turns a measurement durable (#42).** The qualifier veto split
  `scheduled_export` on the underscore and found `scheduled`, so `scheduled_export | null rate |
  41% null` was injected as a durable fact. An identifier in the subject is now a name: a
  qualifier inside it counts only when the identifier names a setting, by ending in the
  qualifier (`export-schedule`, `ruff-pin`), holding a bound (`min_coverage`) or joining a
  qualifier to what would be measured (`max_rows`, `page_size`). A whole-word qualifier still
  vetoes every rule, the exact measures included (`required ci | coverage | 90%` stays durable).
  An "N of M" figure finds its counted noun in the subject too (`appointment rows | eligible and
  exported | 2,454 of 10,346`), and a requirement word in the relation makes it a rule
  (`release gate tests | must pass | 3 of 3`). A count qualified in the relation (`scheduled row
  count`, `spec-required row count`) stays durable: a target, not a reading.
- **`memware exclude --apply` removes what it un-indexes from the store file.** It deleted the
  matching turns and cursors but never scrubbed, so the search index kept each removed turn's words,
  lowercased, on its pages. A synthetic store synced with a transcript holding a token, then
  `exclude --add '*privateproj*' --apply`, left 0 turns and 0 `fts5vocab` terms but 2
  case-insensitive copies of the token in the file (4 with `secure_delete` off). `memware scan`
  reported the term held and exited 1, and a backup taken afterwards copied it. Only a later `prune
  --scrub` removed it. Now, whenever it un-indexes anything, `exclude --apply` runs the same scrub
  as `prune --apply` (`memware.ingest.unindex_sources`, which calls the prune's own scrub step):
  both search indexes merged, one a merge leaves holding deleted terms rebuilt, `VACUUM`, the
  write-ahead log emptied without waiting for a reader while the lock is held, each step announced
  on stderr. Then it checks the index pages for terms no live row holds (`left in the search index`,
  `left_in_index` and `index_check` in `--json`). The line says `nothing` only when the scrub
  finished and emptied the log; otherwise it says `not checked` and why. It names the backup
  destination whose earlier snapshots and mirrored transcripts may still hold the text. It exits 1
  with the command to finish when the scrub did not finish, the log could not be emptied, or the
  index still holds such terms or could not be read. `--json` adds `store_scrubbed`, `scrub_error`,
  `left_in_index`, `index_check` and `backup_dest`. Beliefs are still left in place, as before. **A
  store an exclusion was applied to with 0.8.0 or earlier still holds that text: run `memware prune
  --scrub` once.** So does a store whose pattern was added with `memware config capture.exclude` and
  then applied by a sync, which un-indexes without scrubbing.
- **`memware exclude --add` refuses a pattern written as a path that matches nothing.** Claude Code
  names a project's transcript directory after its whole path with every character but a letter or
  digit a dash (`-Users-me-Developer-olivia-career`), so `'*/olivia-career/*'` matched nothing.
  The dry run printed `transcripts : 0` and a hint that `*/name/*` names a directory, and `--apply`
  saved the pattern and reported success. Now a new pattern that matches no transcript on disk and
  no indexed source says so. When it holds a `/`, `--apply` refuses it, writes nothing and exits 2
  (`refused` in `--json`), and `--force` adds it anyway, for a project that has not run yet. The
  output lists the forms built from the pattern's last name that match something, each with its
  transcript and indexed-source counts (`suggestions` in `--json`). `'*olivia-career*'` comes
  first, because it keeps the project out along with its subdirectories and worktrees, which
  Claude Code keeps in directories of their own
  (`-Users-me-Developer-olivia-career--claude-worktrees-feat`). `'*-olivia-career/*'` comes second,
  and the output says it leaves those sessions indexed. Adding a pattern already in
  `capture.exclude` changes nothing and exits 0.

### Changed
- **Two narrow status rules, from beliefs that stayed injected after going stale.** A relation
  ending in status (`memware PR #31 | ci status | green`, `connection status | connected`) is a
  status when its value is a status word or an instance id (`#31`, `t_…`) is named; a subject
  noun such as job or card is not enough (`backup job | exit status | non-zero on failure` stays
  durable), and a compound "… state" is a design term (`sync indicator | error state | red`). A
  relation naming a finding or a defect (`known issue`, `open issue`, `must-fix issue`,
  `should-fix issue`, `blocker`) is a status unless the value points at where it is tracked or
  states a by-design limitation or a workaround; this also catches `memware 0.4.0 | known issue`
  outside its project, where the manifest rule cannot. Derive's prompt now rejects "a defect, a
  review finding or an open issue: it stops being true when someone fixes it", and says that a
  fix, its cause, a workaround or a by-design limitation would not need re-checking. The labeled
  corpus grows from 115 to 160 cases with no durable case left out; four cases stay missed on
  purpose: `memware sync at 50k turns | latency | 3.7 s` and `personal-os board | open cards
  count | 55`, too close to durable configuration for a word rule, and `scheduled_user_sync |
  row count` and `scheduled_test_run | status`, whose identifiers read like a setting's name.
- `prune --glob --apply` runs the same index check after its scrub and prints `left in the search
  index` (`left_in_index` and `index_check` in `--json`); an index still holding terms of deleted
  rows, or one that could not be read, exits 1, as `exclude --apply` does.
- `docs/keeping-memory-clean.md` explains Claude Code's dash-encoded project directory names beside
  the `'*/-Users-me-gen-runs/*'` example, including a worktree's directory, and compares the
  `*name*` form, which keeps a project out, with the narrower `*-name/*`. It says what `exclude
  --apply` now scrubs, when `left in the search index` can say `nothing`, and that a pattern a sync
  applies, or one applied with 0.8.0 or earlier, needs a `memware prune --scrub`. `docs/memware.1`,
  the README's exclusion example and `memware exclude --help` follow.

## [0.8.0] - 2026-09-24

### Added
- **An optional relevance filter for prompt-time injection, off by default.** The prompt hook and
  the Hermes provider's `prefetch` pick beliefs by keyword, so a prompt about an incident report
  also got a weekly report's file path. With `memware config relevance.mode filter`, memware asks
  TypeSafe's System One model (`jev-1.13.0`, pinned) one yes/no question per candidate, all in one
  request, and injects the candidates at or above `relevance.threshold`, at most k. `shadow` makes
  the same call, logs each (prompt, candidate) pair to `relevance-log.jsonl` for calibration, and
  injects what `off` does. When it is on, the prompt (up to 2,000 characters) and up to 20
  candidate facts go to `api.typesafe.ai`, and nothing else does. A task notification, a hook
  inside a subagent and a session memware keeps out of its store are never sent. With the filter
  off, memware reads no key, opens no socket and prints the same bytes as before. It fails open
  on a missing key, a timeout, an HTTP error, a redirect or a malformed reply, with one attempt
  under a 1.5 s deadline. With a full pool of 20 candidates the hook took 553 ms p50 and 753 ms
  p95, against 84 ms and 99 ms off. It uses the standard library only, with no new dependency.
  `memware config` refuses a bad `relevance.*` value and says what switching the filter on sends.
  `memware nuke` removes the log and `relevance-usage.jsonl`.

## [0.7.1] - 2026-09-23

### Fixed
- **A prune's dry run stays readable for a text of one to three letters.** The output guard that
  keeps a prune from printing its text also matched those letters inside memware's own labels and
  inside the `[removed]` marker, so a dry run for `e` printed `b[removed]li[removed]fs to
  r[removed]dact`. Labels and the marker are now left alone; the text is still withheld
  everywhere else.
- **A redacted belief's key prints with the `[removed]` marker intact.** Key normalization strips
  punctuation at the edges of a field, so a subject beginning with the marker printed as
  `removed] vault|owner`. The key is still made from the already-withheld fields, so no form of
  the text can reach it through normalization.

## [0.7.0] - 2026-09-17

### Added
- **`memware scan` counts every place a value is still stored**
  ([#37](https://github.com/ericwalisko/memware/issues/37)). `prune --containing` reads only
  indexed transcripts, so a transcript kept out of the index, by `capture.exclude` above all, was
  one no memware command could look inside, and verifying a removal meant leaving the tool. `scan`
  walks the transcript source on disk and reports each file holding the value: how many times,
  whether it is indexed, and if not why (`capture.exclude`, the no-capture list, an ignore
  marker, or not synced yet). Every file is read whole, and a value escaped inside a JSON string
  counts too. It checks the store file and its `-wal` for the value's bytes, as given and in any
  case, counts the turns, beliefs and other rows holding it, and reads the search index's own
  pages for the value's terms, including those only a deleted row left, which SQLite's
  vocabulary view does not show. It also reads the `pre-restore` copies beside the store, and with
  `--backups` the mirrored transcripts and snapshot files in the backup destination. A path it
  cannot read is listed with the reason. It is read-only: the store's bytes are counted before it
  is opened, and it is opened so that no write-ahead log is ever checkpointed, and a symlinked
  store is followed to its log. It prints paths and counts, never the value or the text around
  it. The value comes from a prompt that does not echo it, `--value-file`, or stdin (`-`), so it
  stays out of `ps`, shell history and, run outside Claude Code, any transcript. `--json` is
  supported. Exit status: 0 nothing found, 1 found, 2 nothing found but a path could not be read.
- **`memware prune --scrub`** rewrites the store file, removing nothing: the command a prune prints
  when its scrub could not finish.
- **`memware beliefs --stale`** lists the current beliefs injection leaves out, each with its
  reason (`measurement`, `moving_version`, `status`, `contradicted`, `older_version`) and why
  (`pyproject.toml says 0.6.1`). `--cwd DIR` names the project whose manifest is checked.
- **`memware beliefs retract` takes `--stale` or belief ids**, as a dry run unless `--apply`, as
  `--orphaned` does. Rows are kept and each retraction records its reason. Neither reopens what
  a retracted belief had superseded, because that value is older still. An id that names a
  belief no longer current is refused with the reason and nothing is written: it reaches no
  prompt already, and retracting it would move the end of its interval.
- **`memware stats` counts the beliefs injection leaves out, by reason** (`injection.left_out`
  under `--json`), with the window and the manifest versions it read.
- **An upgrading user is told once.** The session-start notice says how many beliefs are no
  longer injected and names `memware beliefs --stale`. The marker is a row in the store's own
  `notice` table, so a memware home that takes no write cannot repeat it or keep it from
  firing. Once it is recorded, a session start only reads it, taking no lock; the one write
  waits at most a quarter second for another writer. It never creates a store.
- **`memware config inject.volatile_days`** refuses a value that is not a number of days, 0 or
  more (`7d`, `-3`), exits 2 and writes nothing.

### Fixed
- **An applied `memware prune` removes the text from the store file, not only from every
  query** ([#36](https://github.com/ericwalisko/memware/issues/36)). A deleted turn stayed
  readable in the file: SQLite frees a deleted row's page without zeroing it unless
  `secure_delete` is on, and builds disagree on that default (Homebrew's Python leaves it off). A
  full-text index keeps a deleted row's words on its pages, lowercased, until it merges, which
  happens on every build and which a case-sensitive search of the file cannot see. A backup
  snapshot taken after the prune copied those index pages, and the `-wal` file kept older copies
  of pages while another process held the store open. And a prune that retracted a belief wrote
  its own command line, text included, into the retraction's reason. Now the store turns
  `secure_delete` on for every connection, a retraction's reason reads `(value withheld)` where
  the text was (and a reason an older prune wrote is rewritten), and an applied prune scrubs the
  file when it removed anything or copies of the text are left that no row accounts for: it
  merges both search indexes, rebuilds one a merge left holding a deleted row's terms, runs
  `VACUUM`, and empties the write-ahead log. It then checks the file and prints what it still
  holds. It exits 1, naming the files and counts and printing `memware prune --scrub` to finish,
  when copies remain or the scrub failed (a lock, a full disk); the removal itself stays
  committed. On a 50,000-turn store a matching prune takes 3–4 s instead of 1.2 s, and one
  matching nothing 1.1 s instead of 0.65 s. Standard error names each scrub step, and says where
  copies may remain that memware never changes: backups made before now and the transcript files.
  `--json` adds `beliefs_redacted`, `beliefs_retracted_by_redaction`,
  `confirmation_sources_redacted`, `retraction_reasons_redacted`, `store_scrubbed`, `scrub_error`,
  `left_in_store` and `backup_dest`.
- **No prune output prints the text it removes.** The retraction a prune cascades into listed the
  beliefs it retracts as they were, so a derived `staging api key = <secret>` printed the secret,
  in the dry run and in `--apply`, in every view. Every field of those records, their keys, the
  notes and any error now read `[removed]` where the text was; `--json` withholds it in values
  only, so the JSON stays valid.
- **A hook's sync gives up quietly instead of waiting a minute.** `memware sync --from-hook` (the
  PreCompact hook runs it in the foreground with a 30 s timeout) waits 5 s for the lock and exits
  0 with nothing printed when it does not get it; the next sync catches up from each cursor.
- **A prune never prints or records its text.** The notes a selector that matched nothing prints
  said `no turn contains 'VALUE'`; they now say `the text`. A text selector written without its
  text asks for it without echoing it, or reads `--value-file` or stdin. A value is one line:
  trailing line breaks are dropped and one that still holds a line break is refused, so a value
  file with a stray blank line cannot make `scan` report a clean store.
- **Writes that must land wait out a long write; recall never does.** A store connection waits
  up to 60 s for another's write lock by default (was 5 s), and its caller can choose a shorter
  wait. On a 150,000-turn store the prune and its scrub held the lock past 5 s, so a hook's sync
  failed with `database is locked` and a Hermes memory write was lost; both now wait and land.
  Recording a use (Hermes prefetch, MCP recall, `memware recall`) waits at most 250 ms and is
  skipped when the lock is not free, and the scrub never waits for a reader while holding the
  lock: with a reader held during a 150,000-turn prune, Hermes prefetch took at most 0.33 s
  (10.6 s before).
- **A hook never waits out a schema upgrade.** The first open after an upgrade that adds a table
  (this release adds `notice` and `confirmation`) takes the write lock. From the prompt hook, the
  session-start digest or the notice, with another writer holding the lock, that open waited 12 s,
  past the hooks' 5 s and 10 s timeouts. A hook now waits 250 ms, says nothing that time, and the
  next open, a sync's or any command's, adds the tables. The notice's own write and a person's
  confirmation follow the same rule for writes nothing depends on.
- **A prune does not report a live row's search term as a copy it failed to remove.** Pruning
  `hunter2` while a turn says `Hunter2` left the term `hunter2` on an index page for that turn;
  the check now counts turns and beliefs that hold the text in another case and reports them,
  exits 0, and does not scrub again on later prunes.
- **`derive` no longer files a measurement as a durable belief, and keeps a short setting**
  ([#38](https://github.com/ericwalisko/memware/issues/38)). The prompt rejected events,
  predictions and intentions, but nothing rejected a dated quantity, so `the table | row count =
  4.2 million rows` became a permanent fact while `The retry limit is now set to 5` was dropped
  as `value too short`. The prompt now rejects measurements (counts, row totals, percentages,
  rates, sizes, durations, "N of M" figures) and transient state (the version a branch, build or
  install is currently at; the status of an issue, PR, run or check; what a PR contains) on the
  same footing as events, with one test for both: would the value need re-checking to know it is
  still true? Its vague-subject rule now has a concrete test: a determiner plus a generic noun
  with no name ("the table", "the repo", "the worker") names nothing. The deterministic gate
  backs both with no model call: it rejects a generic-noun subject, and a triple that
  `memware.volatile.classify` names a measurement, a moving version or a status, so a weaker
  model still writes less rather than wrong. A one-character value is admitted when it is a
  number and the relation names a setting (`retry limit = 5`).
- **The Hermes provider applies the same rule.** Its `prefetch` leaves out a belief memware
  marks `volatile` (honouring `inject.volatile_days`) and its header no longer claims facts are
  currently valid. The staged upstream copy gets the equivalent change and still works against a
  memware that predates the mark. Neither has a project directory, so the manifest rules apply
  only to the Claude Code hooks.

### Changed
- **The prompt hook and the session-start digest stop injecting beliefs that were true when
  recorded and are wrong now.** A derived belief closes only when a later derive supersedes the
  same key, which rarely happens, so `memware main branch current version: 0.4.0`, `built memware
  wheel version: 0.5.0` and `memware test suite test count: 91 tests` reached every session under
  "Known facts (currently valid…)" long after the repository moved on. None of them is an orphan,
  so `retract --orphaned` and `prune` never touched them. Both unsolicited readers now leave out:
  - a derived belief `memware.volatile` classifies, **unambiguously**, as a **measurement** (a
    count or total of rows, records, tests, files, lines, commits, duplicates, accounts, users or
    downloads; a magnitude or a comma-grouped number of 1,000 or more beside one; an "N of M"
    over one; a relation that is exactly progress, coverage or null rate), a **moving version**
    (a version called current, latest, built, installed, deployed, released or on main) or a
    **status** (a relation that is exactly status, state or progress, with a status word for a
    value or an instance for a subject: `card t_cd03d14d status: review`, `graph_health scan
    status: …`). Precision over recall: hiding a durable fact silently removes something someone
    relied on, while a stale belief that slips through is the old behaviour and `memware beliefs
    retract ID` removes it. So a qualifier (slo, sla, target, threshold, budget, commitment,
    fail under, min, max, limit, default, initial, final, required, desired, every, schedule,
    check, and their like) always means durable, and anything in doubt is durable:
    `api p99 latency slo: 200ms`, `ci status check: required`, `order state machine final state:
    completed`, `main branch python version: 3.12`. `tests/data/volatility_cases.jsonl` holds 115
    labeled cases: none of the 69 durable ones is left out, and the 13 volatile ones the narrow
    rules miss are kept there, marked, so the tradeoff is explicit. The derive prompt carries
    the fuzzy judgment for new beliefs, where the model sees the excerpt. It is left out by
    default; `memware config inject.volatile_days N` injects one while it is younger than N days.
    The default is 0 (never) because the reported version belief was one day old and already
    wrong, so no multi-day window would have kept it out;
  - inside a project whose manifest declares a version (`pyproject.toml`, including a hatch
    `[tool.hatch.version] path`; `package.json`; `Cargo.toml`), a belief about the project's own
    version that differs from it (**contradicted**), and a belief naming an older version of
    the project beside its name, such as `memware 0.4.0 config format` (**older version**).
    A declared version is checked only against beliefs whose subject names the package that
    declares it, never another package's; a version a build tool computes (setuptools-scm) and
    a `0.0.0` placeholder are never checked against. Only the project root's manifests are
    read, not a monorepo's nested packages.
  A person stating a fact is a decision to keep it: a belief with reliability above derive's
  0.5, or a source that is not a `memware:session/` pointer (`remember`, `memware assert`), is
  exempt from all of it. So is a derived belief a person has since confirmed, by asserting the
  same value (`memware assert`, `remember`) or approving it in `memware review`: that is how a
  fact the gate left out is kept. The confirmation is a row beside the belief; the belief row
  keeps its session source. Nothing is deleted or hidden: a left-out belief stays in `memware
  beliefs`, `recall` and the MCP tools, which now mark it with `volatile` (its class). The
  classification is regex and word lists, no model and no network, because the prompt hook runs
  it on every prompt.
- **An applied `memware prune` with a text selector redacts that text in beliefs.** A belief that
  quoted a pasted secret kept it: prune never rewrote a belief row. Now every belief whose subject,
  relation, value or free-text source holds the text, matched as the selector matches turns, has
  it replaced with `[removed]`, in any status (committed, candidate, rejected, retracted,
  superseded) and whether derive filed it or a person stated it, because removing a secret
  outranks the rule that a person's belief is never retracted. The key follows a rewritten subject
  or relation. A committed belief is also retracted, with the reason `memware prune: text redacted
  (value withheld)`, by its status alone: its id, `valid_from`, `valid_to` and supersession links
  stay, and no older value is reopened. A belief already retracted keeps its retraction. A
  confirmation's source that quoted the text is redacted too. A source memware wrote itself
  (derive's `memware:session/<id>/turn/<n>` pointer, the Hermes provider's `hermes built-in memory
  (…)`, an approval's `review #N approved`) is provenance and is never matched or rewritten. An
  open review whose candidate or incumbent is redacted is closed with the decision `redacted`, and
  approving a redacted or retracted candidate is refused. No belief row is deleted, and none is
  merged, even one redaction makes identical to another. The dry run lists the beliefs it would
  redact by id. An `--apply` whose redaction would rewrite more than 20 beliefs, or any belief for
  a text shorter than 6 characters, is refused whole: nothing is written, the counts are printed,
  it exits 2, and `--allow-broad-redaction` applies it anyway. On a synthetic ledger of 330
  beliefs, `api` would have redacted 157 and `memware` 310, 300 of them by rewriting derive's
  session pointers.
- **The injected blocks say what they are.** The prompt hook's header is now `Known facts from
  your memory ledger, each with the date it was recorded:` and the digest's `Beliefs about this
  project from your memory ledger, each with the date it was recorded:`; each line ends
  `(recorded YYYY-MM-DD)` instead of `(since …)`. Neither claims a fact is currently valid.

## [0.6.1] - 2026-09-16

### Changed
- **`memware prune --turns-containing` matches text anywhere in a turn, and the prefix match it
  used to be is `--turns-starting-with`** ([#32](https://github.com/ericwalisko/memware/issues/32)).
  `--turns-containing X` removed only turns that began with X, so a value pasted
  mid-conversation (a token, a password) could not be selected, and the dry run answered
  `turns to remove : 0` for a store that still held it. It now selects every turn holding X. The
  new `--turns-starting-with X` keeps the prefix match, which is still the right tool for a
  recurring harness preamble. Both match literally and case-sensitively, as `--containing`
  does: `_` and `%` are no longer wildcards, and `rollout` no longer matches `Rollout`. A turn
  selector takes no other selector, and combining one with `--glob`, `--containing` or the other
  turn selector exits 2 (`--glob` and `--containing` used to be ignored silently). The library
  follows: `prune(turns_containing=…)` is a substring match, `prune(turns_starting_with=…)` is
  new, and `prune_turns` takes exactly one of `containing` and `starting_with`.
  **Migration:** a script or cron that runs `memware prune --turns-containing PREFIX` to strip a
  boilerplate prefix should run `--turns-starting-with PREFIX` instead, because a substring
  match also removes every turn that quotes the prefix. A library call
  `prune_turns(store, containing=PREFIX)` becomes `prune_turns(store, starting_with=PREFIX)`.

### Fixed
- **`memware prune --containing` reads the whole transcript**
  ([#33](https://github.com/ericwalisko/memware/issues/33)). It decided by the first 200 KB of
  each file, so a value past that point, which is most of a long session, was never found and
  the dry run reported `sources to un-index : 0`. It now reads every file to the end, a megabyte
  at a time, with an overlap so a value that spans two reads still matches. Sync's skip markers
  and the backup mirror still check only a transcript's head, as documented.
- **A prune that matches nothing says what it searched.** A bare `0` read the same as a clean
  store. When a selector matches nothing, `prune` prints to stderr what it searched and how
  (`no turn starts with 'X' (1,204 searched, matched literally and case-sensitively); 2 turns
  contain it past the start: try --turns-containing`), and names what another selector would
  reach: turns that hold the text past their start or in another case, and indexed turns that
  still hold a value no transcript file on disk does. `--containing` also names the indexed
  sources it could not read because the transcript file is gone, and `--turns-starting-with`
  the turns it leaves holding the text past their start. Standard output, `--json` and
  `--plain` are unchanged.
- **`memware stats` no longer conflates a retractable orphan with a stale citation.** The
  `beliefs from no indexed turn` line merged two different counts: beliefs whose cited session
  has no turn left at all (`memware beliefs retract --orphaned` acts on exactly these), and
  beliefs whose cited turn id no longer exists even though the session is still indexed — a
  citation left dangling by re-indexing, not evidence that is actually gone. It read as "cleanup
  needed" even when the retractable count was zero. The line is gone; `stats` now prints
  `beliefs citing an unindexed session` and `beliefs with a stale turn citation` separately, the
  retract call-to-action fires only for the first, and `--json` exposes both under
  `utilization.beliefs_orphaned` and `utilization.beliefs_stale_turn`.

## [0.6.0] - 2026-09-16

### Added
- **Beliefs whose evidence was un-indexed are retracted.** A derived belief cites
  `memware:session/<id>/turn/<n>`. When that session left the index, the belief stayed
  committed and went on reaching prompts as a known fact. A new status, `retracted`, closes a
  belief at its own start (`valid_to` = `valid_from`, as a rejected candidate is closed). The
  belief leaves `recall`, the prompt hook, the digest, `memware beliefs` and the
  `beliefs_current` count. It stays in the history of its key with when and why it was
  retracted, kept in a new `retraction` table beside `belief`, which an existing store gains on
  open with no migration. No belief row is deleted. If the retracted belief had superseded a
  committed value, that value becomes current again. If a later belief had already superseded
  the retracted one, the older value closes where that later one starts. A belief whose source
  is not a session pointer (anything a person passed to `remember` or `assert`) is never
  retracted. Beliefs whose source names the session in free text are listed as kept. A value
  that arrives late, dated before the current one, skips retracted beliefs when it takes its
  place in the timeline, as it skips rejected ones, so it never reinforces a retracted row.
- **`memware prune` cascades into the ledger.** It retracts the beliefs derived from every
  session it leaves with no turn, in the same transaction as the delete. That covers whole
  sources and `--turns-containing` alike, and the library's `prune_sources` and `prune_turns`
  do it too. The new `memware.ingest.prune` takes `apply=False` for a plan.
- **`memware beliefs retract --orphaned`**: the one-shot for beliefs whose cited session is
  already gone, from an earlier prune or from a sync that skipped a listed or marked
  transcript. A sync never changes a belief. The command has the same dry-run and `--apply`
  shape as `prune`.
- **`memware stats` counts beliefs citing an unindexed session**
  (`utilization.beliefs_orphaned`), with a verdict line naming the one-shot when there are any.
- **`capture.exclude`: path globs that no sync indexes and no backup mirrors.** `MEMWARE_NO_CAPTURE`
  reaches only the processes a run starts, and a marker needs its text inside the transcript, so a
  generator whose author forgot both was captured. A pattern lives in the machine's config and
  names a run by the directory it ran in. It is matched against the whole resolved transcript
  path, as `memware prune --glob` matches (`*` crosses `/`, a leading `~` is expanded), so
  `*/-Users-me-gen-runs/*` covers a Claude Code project directory's sessions and their subagents.
  Every sync (`sync_file`, `sync_tree`, the hooks, the catch-up, `backfill`, `setup`, the Hermes
  provider) skips a matching transcript and un-indexes it if it was indexed before, exactly as for
  a skip marker. `memware backup` never mirrors it, counts it under `transcripts_skipped_glob`
  beside the no-capture and marker counters, lists copies an earlier run made under
  `transcripts_left_in_backup`, and never deletes from the destination. The three layers sit side
  by side, and a transcript is counted under the first that names it.
- **`memware exclude`** lists the patterns with the transcripts on disk and the indexed sources
  each one matches, and the share of the transcripts on disk they hide together. `--add GLOB` and
  `--remove GLOB` print what would change and write nothing without `--apply`; the dry run opens
  the store read-only and never creates one. `--apply` writes `capture.exclude` and un-indexes
  every indexed source the patterns match, including sources whose transcript has left the disk,
  which no sync would visit again. Like a sync, it retracts no belief; it reports how many beliefs
  now cite an unindexed session, for `memware beliefs retract --orphaned`. Removing a pattern
  re-indexes nothing by itself; the next sync does.
- `memware stats` shows the patterns and how many transcripts on disk they hide (`capture` in
  `--json`; the tree is walked only when a pattern is set). `stats`, `exclude` and `backup` warn
  when the patterns hide half or more of the transcripts on disk.
- `docs/keeping-memory-clean.md` gains Layer 3 and a table of how the no-capture list, path
  exclusions and skip markers relate, with the guidance that a generator should run from a
  working directory of its own so a pattern can name it without excluding interactive sessions.

### Changed
- **`memware prune` is a dry run unless `--apply` is given.** It prints the sources and turns
  it would remove, the beliefs it would retract, the predecessors it would reopen or relink, and
  the stated beliefs it keeps, and writes nothing. Scripts that ran `memware prune` to delete
  must add `--apply`. `--json` keeps `sources_pruned` and `turns_removed` and adds `applied`,
  `sessions_emptied`, `retract`, `reopen`, `relink` and `keep`.
- `memware prune` needs one of `--glob`, `--containing` or `--turns-containing` and exits 2
  without one. With none, it used to un-index every source.
- **`memware derive` reads interactive sessions only by default.** Claude Code writes an
  `entrypoint` on every transcript record (`cli` for an interactive session, `sdk-cli` for
  `claude -p`), and a new `turn.entrypoint` column keeps it; the Claude Code parser sets it and
  parsers that cannot know leave it NULL. The new setting `derive.sources` defaults to
  `interactive`, which skips turns from `claude -p`, the Agent SDKs (`sdk-ts`, `sdk-py`), the
  GitHub Action and `mcp serve`. Those turns stay indexed and recallable; they no longer become
  beliefs. On one machine 1,561 of 1,719 transcripts were `claude -p` sessions, eval scaffolding
  among them, so a store that derived from everything filed facts from prompts. Headless runs
  that hold real decisions opt back in with `memware config derive.sources all`. A turn with no
  entrypoint, and one with an entrypoint the list does not name (an IDE extension, the desktop
  app), is read as interactive, so the default never drops what it cannot label. The watermark
  still moves past skipped turns: switching the setting changes what the next run reads, and
  `--since` re-reads older turns. A value other than `interactive` or `all` makes derive exit 2
  before any provider is built.
- `memware derive --plan`, and a run, print the setting and how many new turns each setting would
  read (`turns : N under interactive, M under all`), so the cost of the choice is visible before a
  run. The plan's `--quiet` summary gains those two lines.
- **Schema version 3.** An existing store gains `turn.entrypoint` on first open, with no row
  removed, and its indexed Claude Code turns take the entrypoint their transcript's first
  conversation record carries, if the transcript is still on disk. Turns whose transcript is gone
  stay NULL. A configured backup destination gets a safety snapshot first, as for every
  migration. `memware read --json` rows carry the new field.
- **`memware stats` shows where the store came from**: sessions, turns and current beliefs by
  entrypoint (a belief counts under the turn its source pointer names), beliefs from no indexed
  turn, and the five project directories holding the most sessions with their share, so a
  generator that wrote much of the store is visible without an audit. `--json` adds
  `provenance` and `derive.sources`; `derive.turns_pending` counts what the setting reads.
- `memware beliefs retract` with no relation is now the retract command. A key whose subject is
  `retract` still reads as history with `memware beliefs retract RELATION`.

## [0.5.0] - 2026-09-15

### Changed
- **MCP tool descriptions say when to call them, not only how.** Recall fires only when the
  model elects to call it, and it competes with grep, so its description now opens with an
  explicit "Call this when" list (past decisions and their rationale, rejected alternatives,
  why something is the way it is, earlier sessions, cross-repo, anything not in the working
  tree, and before answering "I don't know") and a "Not for" line (code in the tree: grep
  it), with the phrasing how-to tightened behind it, all under 130 words. `beliefs` and
  `read_session` each gained a trigger line. A test holds the budget and the triggers. The
  Hermes provider's tool schema is unchanged.
- The README, `docs/scheduling.md` and `memware derive --help` no longer describe the dry run
  as side-effect free. A dry run sends every excerpt to the provider and skips only the write.
  `--plan` is the view that sends nothing. `--apply` and `--plan` are mutually exclusive.
- `memware derive --chunk` rejects values below 1 instead of silently treating 0 as the default.
- `memware stats` human output is labeled `field : value`, one per line, like the record
  listers (it was one line of JSON). `stats --json` is a superset: the existing keys are
  unchanged, and the new sections are nested under `derive` and `utilization`.
- Belief activation no longer grows from hook injection: `memware context` (the
  `UserPromptSubmit` hook) no longer records a use for the beliefs it injects, so `use_count`
  and `last_used` mean an agent or a person retrieved the belief.

### Added
- **`memware digest`, injected at session start.** The prompt hook injects beliefs only and
  nothing until the ledger fills, so most sessions never saw memware content, and a model that
  has not seen it rarely calls recall. A foreground `SessionStart` entry beside the notice
  (`memware digest --from-hook`, 5 s timeout) now injects one block of at most 1,200
  characters. It opens with "memware has N sessions and M beliefs for this project; call recall
  for past decisions, earlier sessions, anything not in the working tree." It then lists the
  project's 5 most recent sessions, each as its date and first prompt clipped to 120
  characters, and the currently valid beliefs whose subject shares a whole word with the
  directory, repository or package name (`pyproject.toml`, `package.json`). The project is
  scoped by transcript path, the way Claude Code names its per-project directories, and
  answered from the existing `(source, seq)` index with no search. Inside a git repository the
  primary checkout and every live worktree count as one project. The starting session is left
  out, and nothing the digest reads counts as a use. It prints nothing for a project with no
  indexed session or when there is no store, and never creates one. `-k`, `--max-chars` and
  `--cwd` change the defaults. Only Claude Code transcripts are covered, and sessions from a
  removed worktree drop out of the digest but not out of recall (`docs/integrations.md`). Like
  the notice, the hook exits 0 with no output when `memware` is missing or too old to know
  `digest`.
- **`memware derive --plan`** — the no-network view of a run. It gathers the excerpts exactly as
  a run would (same watermark, session cap and dedupe) and prints each one with its session and
  source pointer. It then prints the session, excerpt, character and model-call counts and the
  destination (provider and model, or the `OPENAI_BASE_URL` endpoint), and stops before any
  provider exists. No model call, no writes, no run lock. It works with no `claude` on PATH and
  no `OPENAI_*` and says what a real run would still need. Honours `--since`, `--max-sessions`,
  `--provider`, `--model` and `--chunk`; `--quiet` keeps only the summary.
- **`memware stats` says whether memory is doing anything.** Two new sections beside the six
  counts. *derive*: whether `derive.auto` is on, runs, the last run and its age, the watermark
  against the latest turn id, and how many turns are not yet derived — "never run" when there
  is no state file. *utilization*, from the `use_count`/`last_used` columns recall already
  writes: beliefs and turns recalled in the last 7 and 30 days, how many turns were ever
  recalled (and what share of the store that is), and when anything was last recalled.
- A plain-language `verdict` line in the human output when the store is inert: turns but an
  empty ledger because derive has never run; `derive.auto` off with the last run over 30 days
  old and turns waiting; or nothing recalled in 30 days. A derive that ran and found nothing
  no longer looks the same as one that never ran. `--json` carries the same facts as fields
  and prints no verdict.
- **`memware setup` asks about `derive`.** After the backup steps, setup says what derive
  does and where the excerpts go: Haiku through the Claude Code CLI on your own
  subscription, or the OpenAI-compatible endpoint you configured. It points at
  `memware derive --plan` for a preview that makes no network call, then asks whether to
  switch on the automatic run. Setup writes either answer, so a decline sticks. `--yes`
  and a closed stdin leave `derive.auto` unchanged, so setup never switches it on
  without an answer.
- **The Claude Code plugin says `derive` exists, at session start.** Someone who only uses
  the plugin never types a memware command, so the hint `stats` prints never reached them.
  A new foreground `SessionStart` entry runs `memware notice --from-hook`, and Claude Code
  shows the same hint as a line under the session header. It shows at every session start
  until setup has asked (setup runs on 0.4.0 or later) or `derive.auto` is set either way.
  It reads only the config file, never the store. It prints nothing after a compaction or
  when the config will not parse. It exits 0 with no output when `memware` is missing or
  too old to know `notice`. `memware notice` prints the same lines in a terminal.

### Fixed
- **`MEMWARE_NO_CAPTURE` sessions were indexed and copied to the backup folder.** The variable
  was checked only by `memware sync --from-hook`, in the one process that carried it. The
  plugin's `SessionStart` catch-up (`memware sync`, since 0.2.6) runs in the next session without
  it and indexed every such transcript still on disk; `memware backfill` and `memware setup` did
  the same. The transcript mirror in `memware backup` (since 0.2.0) copied them, and it also
  copied transcripts carrying a skip marker, into `<dest>/transcripts`, which is often a synced
  folder. The Hermes provider never checked the variable. Now every `--from-hook` command that
  runs under the variable (`sync`, `context`, `notice`, `digest`) adds the payload's
  `transcript_path` to `<home>/no-capture.txt`. The start and prompt entries record it, so a
  force-killed session is covered, and recording never changes a hook's output. Every sync skips
  a listed transcript and the subagent transcripts Claude Code keeps beside it in
  `<session>/subagents/`, and un-indexes any of them indexed before. The mirror skips the same
  files and marker-tagged transcripts. `memware backup` reports `transcripts_skipped_no_capture`
  and `transcripts_skipped_marker`, plus `transcripts_left_in_backup` for copies an earlier run
  made, which it never deletes. The Hermes provider captures nothing under the variable. Limits: a
  session that ran no memware hook and carries no marker still cannot be recognised, and sessions
  indexed or mirrored before this release cannot be identified afterwards. Un-index known paths
  with `memware prune --glob`/`--containing` and delete their copies from the backup folder by
  hand (docs/keeping-memory-clean.md). `claude -p --no-session-persistence` writes no transcript.
- `memware setup` printed the mirror's result object instead of the number of transcripts it
  mirrored in its first-backup line.
- `derive --if-stale` read the last run as an hour older than it was whenever the local zone
  was on daylight time; the age is now UTC arithmetic.
- Upgrading to 0.4.0 never mentioned `derive`. Derive is off by default, which is right,
  since it sends transcript excerpts to a model. But nothing said it existed: the setup
  hint only checked that setup had run at some point, never on which version. `init`,
  `backfill` and `stats` now print a one-line hint when a version added a feature that
  sends data to a model and setup has not asked about it yet. For `derive` that means
  setup last ran before 0.4.0 (or never) and `derive.auto` is not set. The hint stops once
  setup runs on 0.4.0 or later, or once `derive.auto` is set to either value. It stays
  silent from hooks and with `--json`.
- `memware config KEY VALUE` and `memware setup` now write only the keys you set. Both
  used to save the whole merged config, which recorded every default as if you had chosen
  it. A default changed in a later release then never reached you, and "never asked about
  derive" looked the same as "declined". Configs saved that way on 0.4.0 already hold
  `derive.auto: false`, so those installs will not see the new hint.

## [0.4.0] - 2026-09-09

### Added
- **`memware derive`** — fill the belief ledger from the transcripts. Reads every turn
  indexed since its last run, has a model propose `(subject, relation, value)` triples for
  the sentences that look like durable facts, and files only those that pass a
  deterministic groundedness check (every word of the value must occur in the excerpt).
  Incremental (watermark beside the store), dry run by default, `--apply` to write.
  Providers: `claude-code` (default — the Claude Code CLI on your subscription, Haiku,
  nothing to configure) and `openai` (any OpenAI-compatible endpoint via `OPENAI_*`).
  Exit codes 2 (not configured) and 4 (provider unavailable, nothing written) are the
  scheduling contract.
- **`memware config derive.auto true`** lets the Claude Code plugin's session-start hook
  run `derive` in the background, at most once a day — no cron, no always-on machine.
  `docs/scheduling.md` covers LaunchAgents (catch up after sleep), systemd timers
  (`Persistent=true`), and plain cron for those who want a clock instead.

### Fixed
- **`memware backup` no longer aborts on one unwritable transcript.** The mirror opened
  each target with `shutil.copy2`, and a synced destination (Dropbox observed) evicts
  already-uploaded files to dataless placeholders — opening one of those for write makes
  the sync engine materialise it first, which failed with `OSError: [Errno 11] Resource
  deadlock avoided` roughly half the time. That took down the whole mirror (and the
  cron/hook exit code) even though the snapshot before it had already succeeded. The mirror
  now copies to a temp file beside the target and `os.replace`s it in, so a target is never
  opened for writing directly, and a file that still can't be written is skipped and
  reported (`transcripts_skipped` in `--json`, one stderr line each) rather than raised —
  best-effort, retried on every run.

## [0.3.0] - 2026-09-04

### Added
- **`--plain` output** for `recall`, `beliefs`, and `read`: tab-separated, id-first, one
  record per line (tabs/newlines in values collapse to spaces), for piping to fzf/awk/cut.
- **Shell completions**: `memware completions {bash,zsh,fish}` prints a completion script
  (generated from the parser via shtab). New `memware[shell]` extra.
- **`memware assert -`**: batch-assert tab-separated `subject/relation/value[/source]` lines
  from stdin (blank lines and `#` comments skipped). Pairs with `beliefs --plain | cut` for
  an `$EDITOR` round-trip.
- **Richer `--help`**: per-command examples and an ENVIRONMENT/FILES/ACCESSIBILITY epilog,
  option defaults shown; duplicate global flags hidden from subcommand help.
- **XDG Base Directory support** for fresh installs: the memware home resolves to
  `$MEMWARE_HOME`, else an existing `~/.memware`, else `$XDG_DATA_HOME/memware`, else
  `~/.memware` — so an existing install is never migrated. The store path follows it.
- Man page (`docs/memware.1`), `docs/editor-integration.md` (emacs/vim/neovim/fzf recipes,
  no plugins), and `docs/accessibility.md`.

### Changed
- **Accessibility**: memware emits no colour at all (so `NO_COLOR` is honoured by
  construction and nothing depends on colour). The default human output is now labeled
  (`field : value`, one per line, empty fields skipped) — linear for screen readers. New
  `--ascii` flag and `MEMWARE_ASCII`, plus automatic fallback on a non-UTF-8 locale, replace
  the `…` elision glyph with `...`.

## [0.2.6] - 2026-09-03

### Added
- A `SessionStart` plugin hook that catches up any session whose `SessionEnd` never ran. Some
  environments force-kill Claude Code — a worktree/pane manager can `SIGKILL` the process
  group on close, and a `SIGKILL` cannot run `SessionEnd` — so its sync + backup were skipped.
  On the next start, a bare `memware sync` (new: no path = catch up the configured
  `backup.transcript_src`, default `~/.claude/projects`) plus a throttled backup run,
  **backgrounded** so startup is never delayed. Raw transcripts were durable regardless; this
  makes the *index* current without relying on a clean exit.

### Changed
- The store now sets `PRAGMA busy_timeout=5000`, so a concurrent writer waits and retries instead of failing with "database is locked" — the SessionStart catch-up, a session-end sync, and the backup cron can now overlap safely.

## [0.2.5] - 2026-09-03

### Added
- `memware setup` is now a guided one-time walkthrough for both new installs and upgrades from
  a pre-backup (pre-0.2) version: it offers to index the sessions already on disk, helps pick a
  storage-agnostic backup destination, takes a first backup, and prints the operating guidance
  (automatic session-end backups, `MEMWARE_NO_CAPTURE`, the wipe trap). `--yes` runs it
  non-interactively. A one-line hint points anyone who has never configured backups at it, and
  stops once setup has run or a destination is set.

### Fixed
- The Claude Code plugin manifest version was stuck at 0.1.1 across every release, so
  `claude plugin update` compared 0.1.1 to 0.1.1 and never reinstalled — no plugin or hook
  change (e.g. the 0.2.x automatic session-end backup hook) could reach an installed
  machine. Both manifests now track the package version, enforced by
  `tests/test_plugin_manifest.py` so it cannot silently drift again.

## [0.2.4] - 2026-09-03

### Fixed
- Recall now collapses turns whose quoted text is **byte-identical** to a higher-ranked hit, so a
  scheduled-automation prompt captured on many days takes one result slot instead of several. The
  static skip-prefix list (a schema-v2 sweep) only catches harness-injected boilerplate; a user's
  own repeated cron/system prompts are real turns it can never match. Collapse is a recall-time
  view — every turn stays in the store, a session still reads back whole, and distinct findings
  inside those sessions still surface. Deterministic, model-free; opt out with
  `collapse_duplicates=False`.

## [0.2.3] - 2026-09-03

### Fixed
- Backup retention now **promotes**: a snapshot ages forward through the 1/3/7/14-day tiers
  instead of being pruned between them. The previous rule pruned every snapshot at age ~2, so a
  daily-backup loop only ever kept a 0- and 1-day-old and never built a 3/7/14-day-old. Retention
  keeps the newest plus the oldest per age band, always has a fresh ~1-day-old, drifts within
  older tiers, prunes past the largest tier, and stays bounded (~5). Verified with a 30-day loop.

## [0.2.1] - 2026-09-03

## [0.2.0] - 2026-09-03

### Added
- Automatic backups with no scheduler: the Claude Code plugin and Hermes provider run a throttled `memware backup --if-stale` at session end (config `backup.auto`, `backup.auto_interval_hours`), so backups ride usage and survive a sleeping laptop. `--if-stale HOURS`/`--quiet` make `backup` safe to call from any hook or cron.
- Backups: `memware backup` writes a consistent snapshot (VACUUM INTO) to a storage-agnostic
  folder (Dropbox/iCloud/Drive/external disk) with tiered retention (newest + 1/3/7/14-day),
  and mirrors transcripts into `<dest>/transcripts` so they outlive the OS's 30-day cleanup.
- `memware restore --latest|--from FILE` (saves the current store aside first), `memware setup`
  (interactive backup setup), `memware config` (get/set, e.g. `backup.dest`), and `memware nuke`
  (deletes store + config + all snapshots, guarded by a typed confirmation phrase).
- Safety: a schema migration snapshots the store first when a backup dest is set, and `backfill`
  warns if a backup holds more turns than the store (the wipe-and-re-backfill trap).

## [0.1.3] - 2026-09-03

### Changed
- **Automatic, no user action:** the Claude Code parser skips harness-injected user boilerplate — a skill's `Base directory for this skill:` preamble (re-injected every session that loads the skill) and the local-command caveat — which otherwise crowd recall as near-duplicates. and a one-time store migration (schema v2) sweeps any already indexed on the next open — so backfill, ongoing capture, and existing stores are all clean without running anything. `memware prune --turns-containing TEXT` is the manual escape hatch.

### Docs
- MCP add uses `-s user` so the server is visible in every project; the default `local` scope binds it to one directory and other sessions don't see the tools.

## [0.1.2] - 2026-09-03

### Added
- `memware backfill [ROOT]` — one-time index of existing transcripts (default `~/.claude/projects`), for recall over prior sessions on a fresh install.

### Docs
- README/integrations lead with `uv tool`/`pipx` install so the plugin's hooks find the `memware` CLI on PATH (a plain venv `pip install` does not).

### Added
- **Passage-level index.** Turns are split into ~300-500-token passages at ingest
  (`memware.passage`), anchored by turn id and character offset, and FTS5 now indexes
  passages instead of whole turns. Recall ranks passages, collapses to one hit per turn
  and quotes only that turn's best matching passages (`passages_per_turn`, default 3);
  `read_session` still returns whole turns. On a 24-question fact set this held accuracy
  exactly (fact 24/24, stale 8/8, stale_rate 0) while halving the retrieved context,
  30,403 -> 15,410 characters. The database is ~1.8x larger, since a passage stores its
  own text.
- Existing stores migrate on first open (`PRAGMA user_version` 0 -> 1): `turn_fts` is
  dropped and every turn on disk is chunked, ~5 s for an 18k-turn corpus.
- `memware-eval` reports the median retrieved context size per question.

## [0.1.1] - 2026-09-03

### Added
- Multi-query recall: `memware recall Q1 Q2 …`, MCP `recall(queries=[…])`, Hermes `memware_recall(queries)` — phrasings fused by reciprocal rank so the calling agent supplies synonyms and expected values at call time.
- Persistent skip list: `~/.memware/ignore-markers.txt` and `MEMWARE_IGNORE_MARKERS` — content markers every sync honours, so transcripts predating a marker or the no-capture flag are filtered by signature.
- Evaluation guardrails: `MEMWARE_NO_CAPTURE=1` (hooks/provider/`sync --from-hook` no-op), `sync --skip-if-contains TEXT` / `--exclude GLOB`, `memware prune`, `memware-eval --corpus/--beliefs-from` clean-store builds, `memware.eval.MARKER`.
- Hermes memory-provider plugin implementing the `MemoryProvider` ABC (prefetch, non-blocking sync_turn, session flush, built-in memory mirroring, four recall/remember tools); the repo is a Claude Code plugin marketplace (`claude plugin marketplace add ericwalisko/memware`).
- `integrations/hermes/upstream/`: the Hermes provider packaged as hermes-agent's own `plugins/memory/<name>/` tree — lazy-installed dependency, profile-scoped store, `backup_paths()`, declarative desktop config schema — with tests in their layout, a docs entry draft, and a draft PR description in `docs/upstream-hermes-pr.md`. Prepared, not submitted.
- Turn hits carry `snippet`: the FTS5 window around the matched terms (the head of a long turn often lacks the answer). Default window 96 tokens; `memware recall --snippet-tokens N`.
- Release workflow that publishes to PyPI from a `v*` tag via trusted publishing
  (OIDC, no stored token). It installs the built wheel into a clean venv and refuses
  to upload when the tag and the package version disagree; `RELEASING.md` documents
  the one-time pypi.org setup and the per-release steps.

### Changed
- Stale scoring is positional: an answer is stale only when the old value appears before the current one.
- `memware-eval` mirrors the hook's subject gate for the beliefs context and reports the belief injection rate (overall and on negatives).
- `memware-eval` now scores two contexts per question: `beliefs` (what a prompt-time hook injects) and `beliefs+turns`; negatives pass when the expected value is absent rather than when the context is empty.
- The package version is read from `memware.__version__` by the build backend, so
  `memware --version` and the published distribution cannot disagree.

## [0.1.0] - 2026-09-02

### Added
- Bi-temporal belief ledger with deterministic `(subject, relation)` supersession,
  event-time ordering, reinforcement, and reliability-gated review.
- FTS5 transcript index with BM25 × activation ranking.
- Ingest adapters for Claude Code session JSONL and generic message JSONL, with
  idempotent byte-offset cursors.
- `memware` CLI, optional MCP server, and retrieval-level evaluation runner.
- `ReviewBackend` contract with JSONL and HTTP implementations.
- Claude Code hook bundle and Hermes memory-provider skeleton.
