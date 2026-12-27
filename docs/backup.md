# Backups, restore, and the wipe trap

memware's turns are only as durable as the transcripts they came from. Claude Code deletes
session transcripts after `cleanupPeriodDays` (30 by default), so once a session ages out,
**the memware store is the only copy**. That makes two things important: keep backups, and
never wipe-and-re-backfill expecting old sessions to come back.

## The one trap to know

`rm ~/.memware/memware.db && memware backfill` looks harmless but is not: backfill re-indexes
only the transcripts *currently on disk*. Anything older than the OS retention is gone. If you
wipe, **restore from a backup — do not re-backfill.** memware helps:

- A migration that changes what memware stores takes an automatic safety snapshot first (if a
  backup destination is set), so a memware upgrade is always reversible.
- `memware backfill` warns if a backup holds materially more turns than the current store — the
  signature of a wipe — and points you to `memware restore --latest`.

## Set up backups (storage-agnostic)

A destination is just a folder. Point it at whatever you already sync or keep:

```bash
memware setup          # guided walkthrough: indexes existing sessions (new installs),
                       # picks a folder, offers transcript mirroring, takes a first backup.
                       # Run it on a fresh install or after upgrading from a pre-0.2 version;
                       # `memware setup --yes` accepts defaults non-interactively.
# or set it directly:
memware config backup.dest "~/Dropbox/memware"        # or ~/Library/Mobile Documents/…/memware,
                                                       # ~/Google Drive/memware, /Volumes/backup/memware
memware config backup.keep_days 1,3,7,14              # tiered retention (default)
```

Then snapshot:

```bash
memware backup         # writes memware-YYYYMMDD-HHMMSS.db, prunes to the retention tiers,
                       # and (by default) mirrors transcripts into <dest>/transcripts
```

**Retention promotes.** Because memware only ever *creates* fresh snapshots, retention lets a
snapshot **age forward** through the tiers rather than pruning it in between: it keeps the newest
snapshot and the oldest one in each age band `(0,1] (1,3] (3,7] (7,14]`, so the same file serves
as the ~1-day-old, then the ~3-, ~7-, ~14-day-old as time passes. You always have a fresh
~1-day-old; the older tiers drift a little (that is fine and expected); anything past the largest
tier is pruned. The pile stays bounded (~5). Tune the tiers with `backup.keep_days`.

**Transcripts.** `backup.include_transcripts` (on by default) mirrors your transcript source
(default `~/.claude/projects`) into `<dest>/transcripts`, additively — an append-only archive
that outlives the 30-day cleanup. Already back transcripts up elsewhere? Point memware at that
location with `backup.transcript_src` and it will read from there too.

The mirror never copies a transcript that sync would refuse: one on the no-capture list (a
session run under `MEMWARE_NO_CAPTURE=1`, with its subagents' transcripts), one whose resolved
path matches a `capture.exclude` pattern, or one whose head carries a skip marker (see
[keeping-memory-clean.md](keeping-memory-clean.md)). `memware backup` reports how many it left
out (`transcripts_skipped_no_capture`, `transcripts_skipped_glob`, `transcripts_skipped_marker`),
and warns on stderr when the `capture.exclude` patterns hide half or more of the transcripts. A copy of one that an
earlier run already made is listed under `transcripts_left_in_backup` and on stderr at every
run. memware never deletes from the destination, so remove those copies by hand.

A destination that is a synced folder can also refuse a write outright — Dropbox evicts
already-uploaded files to dataless placeholders, and materialising one on write can fail
with `OSError: [Errno 11] Resource deadlock avoided`. The mirror never opens a target
directly: it copies to a temp file beside it and `os.replace`s it in, so a failed write
never leaves a half-copied file. A target that still can't be written is skipped, not
raised — the snapshot in the same run is unaffected and exits 0, the skip is counted under
`transcripts_skipped`, and the mirror retries it on the next run.

## How it stays current on its own (no scheduler)

Once a backup destination is set (`memware setup`), the Claude Code plugin and the Hermes
provider back up **automatically at session boundaries, at most once per `backup.auto_interval_hours`
(default 20)**. The Claude Code plugin backs up from both `SessionStart` and `SessionEnd`; the
`SessionStart` hook is the reliable one, since some environments **force-kill** Claude Code (a
worktree/pane manager may `SIGKILL` the process group on close) and a `SIGKILL` runs no
`SessionEnd`. This rides your usage rather than a clock, so it is immune to the sleep problem:
a laptop only needs to be awake *while you are using it*, which it is. Nothing to schedule, and
a missed day simply catches up on your next session. Turn it off with
`memware config backup.auto false`.

Both the snapshot and the transcript mirror happen in that one throttled run, so a laptop user
who never sets up a cron still gets: the store snapshotted off-machine, and transcripts archived
before the OS's 30-day cleanup can reach them.

## Scheduling on an always-on machine (optional)

If a box is always on and you want backups on a fixed clock regardless of whether anyone used
it that day, add a scheduled job. Pick the one that fits — and note that **plain `cron` skips
runs that fall while the machine is asleep or off**, so it is the wrong choice for a laptop:

- **macOS — `launchd`** (sleep-tolerant: a missed `StartCalendarInterval` runs on wake):
  a `~/Library/LaunchAgents/*.plist` with `StartCalendarInterval` (hour 3) calling
  `memware backup`.
- **Linux — `systemd` timer** with `Persistent=true` (runs a missed timer on next boot/wake):
  a `memware-backup.timer` + `.service` pair, `OnCalendar=daily`.
- **Linux — `anacron`** if the machine is often off: a daily job that runs when the box is next
  up. Plain `cron` does not do this.
- **Coding-agent cron** (e.g. a Hermes `--no-agent` job): fine on an always-on host; same sleep
  caveat as `cron`.

`memware backup --if-stale HOURS` is safe to call from any of these too — it no-ops if a recent
snapshot already exists, so the automatic session-end backup and a scheduled one never
double up.

## Restore

```bash
memware restore --latest              # newest snapshot in backup.dest
memware restore --from ~/Dropbox/memware/memware-20260901-030000.db
```

Restore copies the current store aside first (`memware.pre-restore-*.db`), so a restore is
itself reversible. The copy includes commits still in the write-ahead log. Close Claude Code and
other memware clients before you restore: something one of them writes while the restore is
running can be lost. Restart any you left open: after a restore over a damaged store they still
write to the old file, and that is lost too. A snapshot that is empty or damaged is refused, and so is a store that stays
locked for 60 seconds or has a `memware derive` running. In each case the store is left as it was.
A store too damaged for SQLite to read is set aside byte for byte, with its `-wal` file if it has
one.

## Delete everything (guarded)

`memware nuke` permanently deletes the store, its config, review files, the relevance filter's
logs, the labeled prompts in `<home>/labels/`, **and every snapshot in the backup destination**. It cannot happen by accident — you must type the exact phrase:

```bash
memware nuke
# This permanently deletes: store, config, N snapshots…
# Type exactly:  DELETE ALL MEMWARE DATA
```
