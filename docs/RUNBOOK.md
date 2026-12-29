# Runbook

What to do, in order, when cubby does something it should not. Owner: the maintainer,
[@DeharengOlivier](https://github.com/DeharengOlivier); security reports go through a
[private advisory](https://github.com/DeharengOlivier/cubby/security/advisories/new) (see
`SECURITY.md`). Every command below runs as the user who installed cubby; none needs root.

This runbook was executed end to end twice on 2026-09-28, by operators working from it
alone, in a throwaway home with a faked service manager; each defect they found was fixed:
`docs/audits/2026-09-28-runbook-drill.md` and `docs/audits/2026-09-28-runbook-drill-2.md`.

`STATE` below is the state folder: `${CUBBY_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/cubby}`
(`cubby doctor` prints it).

## 1. Stop the agent now

The fastest switch, with no service manager involved:

```sh
cubby pause              # the agent moves nothing more, from the next file on
cubby status             # "paused ... no file is moved"
```

The agent stays running (its heartbeat shows it alive) but skips every pass until
`cubby resume`. To take it off the machine instead:

```sh
cubby uninstall          # stops the agent, checks it stopped, removes its launchd/systemd unit
cubby status             # must say "not installed", not "... cubby (pid N) is still sorting"
pgrep -fa 'cubby watch'  # must print nothing (on macOS: pgrep -fl)
```

`cubby uninstall` exits non-zero if the service manager refuses, if the manager still reports
the agent as active (it then keeps the unit file), or if a cubby process still sends heartbeats
after the manager said it stopped (it prints that pid). `cubby status` shows the pid of the
cubby that is sorting: "running (systemd, pid N)", or "not installed, but cubby (pid N) is
still sorting"; `cubby status --json` has it as `agent.live_pid`. Stop it by hand:

- macOS:
  ```sh
  launchctl bootout gui/$(id -u)/com.cubby.agent   # by label, works even without the plist
  launchctl list com.cubby.agent                   # must fail: "Could not find service"
  ```
- Linux:
  ```sh
  systemctl --user stop cubby.service              # works on the loaded unit
  systemctl --user disable cubby.service           # if ~/.config/systemd/user/cubby.service exists
  systemctl --user is-active cubby.service         # "inactive" (or "unknown"), and then:
  cubby status                                     # no pid: "inactive" alone is not enough
  ```
- An agent its manager lost track of, or a foreground `cubby watch`: `kill -TERM <pid>` with the
  pid `cubby uninstall` or `cubby status` printed, then `cubby status` again.

Stopping sends SIGTERM: the agent finishes the file in progress, stops the pass between two
files and exits, so no move is left without its journal line. The launchd and systemd units
give it 60 seconds for that (`ExitTimeOut`, `TimeoutStopSec`) before killing it. Then run
`cubby uninstall` again to remove the unit.

## 2. Keep the evidence

Before undoing anything, copy the state folder. It holds the undo journal, the run ledger,
the heartbeat and (on Linux) the log:

```sh
EVIDENCE=~/cubby-evidence-$(date +%Y%m%d-%H%M%S)
cp -a "${CUBBY_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/cubby}" "$EVIDENCE"
if [ "$(uname)" = Darwin ]; then cp -a ~/Library/Logs/cubby.log* "$EVIDENCE"/; fi
echo "$EVIDENCE"
```

On macOS, an agent of 0.2 or 0.3 logged into its state folder (`~/.local/state/cubby/cubby.log` by default), which the first copy already takes; later versions log to `~/Library/Logs/cubby.log` while the state folder is the default one.

After a rollback to 0.1 (section 4), also copy `~/.local/state/cubby` and, on every platform,
`~/Library/Logs/cubby.log*`: that is where 0.1 writes. These files list the names of downloaded
files: keep the copy private, and delete it once the incident is closed (section 5).

## 3. Put the files back

```sh
cubby history            # recent runs: when, how many moved, how much was undone
cubby log --run ID       # the files one run moved, and any warning it logged
cubby undo               # revert the most recent run that has something left to undo
cubby undo --run ID      # revert a specific run from the history
```

What undo does with each file of the run:

- **Restored**: put back under its original name. If that name is taken now, it is restored
  next to it with a suffix, for example `notes (1).txt`. A category or month folder left
  empty by the undo is removed (only an empty one: anything put there since keeps it).
- **Skipped for good**: the file is no longer where the run put it (moved again, deleted).
  Undo prints `skip (no longer at ...)`. Look for those lines and move such files back by
  hand, if they still exist somewhere.
- **Left in place**: a file is at that place, but not the one the run put there: it was
  replaced by another file of the same name, or changed since (its size or modification time
  differs). Moving it could take a file cubby never moved, so undo prints
  `skip (changed or replaced since the run: PATH is left in place; move it back to ORIGINAL
  by hand if it is yours)`. A folder counts as the same folder while one file that was
  in it when it was moved (the first by name, looking in the folder, then in its subfolders,
  three levels down) is still in it, unchanged: files added, renamed or removed around it,
  and Finder opening it, do not stop undo; a folder deleted and made again does, and so does
  an edit of that one file. A folder with no file in its first three levels counts as the
  same only while nothing was added to it or removed from it, and Finder opening it (which
  writes a `.DS_Store`) is enough to stop undo. A copy of the very same folder
  put back in its place (the same archive extracted again) can pass for it. Runs made by cubby 0.2.0
  and older did not record this, and undo moves what it finds there.
- **Duplicate not recreated**: for a duplicate that `dedupe` deleted, the kept copy changed or
  was replaced since the run. Undo prints `skip (the copy kept at PATH changed or was replaced
  since the run, so the duplicate is not recreated from it)`. Nothing is to be moved back:
  the kept copy is yours, as it is now.
- After a skip of any kind, undo still prints `Restored N file(s).` for the others, then
  `cubby: N no longer where the run put it` or `cubby: N changed or replaced since the run`,
  and exits 1 (0.2.0 exited 0). These entries are settled for good: the run shows as
  `undone`, and running undo again does not retry them.
- **Pending**: restoring failed with an error (a permission, a full disk), or undo could not
  even look at the place the run put the file (a folder on the way is unreadable). Undo prints
  `pending (cannot restore NAME): <error>` (`skip (cannot restore ...)` in 0.2.0), exits 1,
  and the run shows as `partly undone` (or still `undoable` if nothing of it was restored).
  Fix the cause and run `cubby undo --run ID` again; a failed attempt changes nothing, so the
  retry is safe.
- A deduplicated file is restored as a copy of the one that was kept.

Undo appends to the journal and never rewrites it; do not edit the journal by hand.

A run shown as `unknown` is not in the journal. Compaction (once the journal passes 5 MB)
drops only runs that are older than the 200 most recent **and** have nothing left to undo,
so such a run needs nothing. A run that is `unknown` while its files are still misplaced
means the journal was lost or could not be written (`cubby log --warnings` shows
`could not write` lines). Then:

- Do not run plain `cubby undo`: it skips the `unknown` run and reverts the most recent older
  run that still has something to undo. Always name the run: `cubby undo --run ID`.
- Move its files back by hand. Each line of `cubby log --run ID` reads
  `[Category] (reason) old-name -> where/it/went`, relative to the sorted folder (`watching`
  in `cubby status`); move each file from the right-hand path back to that folder under its
  old name. A line `old-name deleted, duplicate of where/it/is` is a duplicate `dedupe`
  removed: copy that file back under the old name only if you want the duplicate again. (cubby 0.2.0 and older log only the old name: look for the file in the category
  folder and its month subfolders, possibly renamed `name (1).ext`, and check its content.)

**In cubby 0.2.0 and 0.1**, a move that failed after linking the file (a read-only folder, during
a run or an undo) left the file under two names, and a retried undo restored `name (1).ext`
beside `name.ext`. `ls -li` shows both names with the same inode number: delete the `(1)` one.
Later versions leave one name.

### After a crash or a power loss

A process killed in the middle of a pass (SIGKILL, the machine going down) cannot leave a
moved file the journal does not know about: before it moves a group of files (up to 64, or
one second of work) the agent writes an intent line for each and flushes them to disk, then
moves them, then writes the move lines. Nothing to do by hand:

- `cubby undo` first settles every unfinished intent from the files themselves, then undoes
  as usual. A file found at its destination is recorded as moved and put back; a file still
  at its source was never moved and is left alone; a move cut between the link and the unlink
  (both names lead to the file) is finished first.
- The next agent pass does the same before it sorts anything, reading only the journal written
  since the last clean pass (`journal.jsonl.clean` beside the journal; a missing or stale one
  only costs a full read).
- `cubby history` does not list a run cut by a crash, before or after it is settled (the run
  has no ledger record; measured in `docs/audits/2026-12-29-rollback-0.5.md`). Run `cubby undo`
  (it finds the run) rather than judging from `history` alone.
- A move across disks (the watched folder and a category folder on different disks) is
  copied, not renamed, and used to be cut in two by a crash: the file, or half a folder, was
  left under its real name, truncated. It no longer is. The copy is written to a hidden
  partial name in the destination folder (`.cubby-partial-<16 hex digits>`), flushed to disk,
  then renamed to its real name, and only then is the original deleted; a folder is copied
  whole the same way, then renamed in one step. A hidden `.placed` mark beside it exists from
  just before that rename until the original is gone. After a crash, nothing to do by hand:
  the next pass and `cubby undo` remove a partial copy whose original still stands, and
  finish a move whose copy was renamed into place (the original is deleted, and the move is
  journaled so `cubby undo` can put it back) only when the mark is there and every file of
  the original is in the copy, byte for byte. A copy with no mark is never taken as ours:
  both copies stay and the file is filed again as `name (1)`.
- What a crash across disks can still leave: a hidden `.cubby-partial-*` entry in a category
  folder when its original is gone (never removed, since it could be the only copy; look
  inside before deleting it), and a folder whose original was half removed when that original
  was edited meanwhile (both copies stay; the original is filed again as `name (1)`). A move
  that fails on the disk (full, read-only) removes its partial copy and leaves the original.
  Not covered: a power loss on a disk or a mount that does not honour `fsync` (some network
  shares), where the rename may reach the disk before the bytes.
- A file that was written to between being planned and being moved is still recovered: the
  intent is read again just before the group moves, and recovery also accepts the same inode
  with a changed size or time once the source name is gone. A file whose identity could not be
  read at all (the source vanished or was unreadable when the group was flushed) is never
  taken as moved: it stays where it is and is not undoable.

## 4. Roll back to a previous version

### From 0.5 to 0.4

Before downgrading, run `cubby undo` (or let one 0.5 agent pass run, or `cubby run`) so that no
unfinished intent is left in the journal: 0.4 cannot recover intents, and its compaction drops a
run whose only lines are intents, so a file moved just before a crash would no longer be
undoable. Then follow the steps below with `@v0.4.0`. 0.4 skips the `intent` and `void` lines
and reads the completed moves as before (checked against the vendored 0.3.0 and 0.4.0 readers,
`tests/test_write_ahead.py`). When rolling forward again, 0.5 settles whatever 0.4 left. Rehearsed on 2026-12-29 with an
unresolved intent in the starting state, recovered once by `cubby undo` and once by `cubby run`,
then 0.4 and back to 0.5 in a throwaway home (`docs/audits/2026-12-29-rollback-0.5.md`): 0.4
lists, sorts and undoes (including the moves 0.5 recovered, with a second `cubby undo`), and 0.5
reads and undoes what 0.4 wrote.

### From 0.4 to 0.3

Follow the steps below with `@v0.3.0`; 0.3's `cubby install` accepts the recorded options
(no flag was added in 0.4). Compatibility, measured in the rollback rehearsal of 2026-09-28
(0.4 to 0.3 and back, in a throwaway home, `docs/audits/2026-09-28-rollback-0.4.md`): 0.3
reads the config 0.4 writes, lists, sorts and undoes 0.4's runs, and 0.4 reads 0.3's runs
back. What a rollback gives up, from the 0.4 changelog rather than the rehearsal:

- `--no-content` is accepted by 0.3's `cubby install` but not passed on to the agent, which
  reads file contents again. Set `content_scan = false` in the config file instead, which 0.3
  honours.
- File names are shown raw again in the terminal and in notifications (SEC-08-004), and a
  folder named like an invoice is renamed and filed as one.
- On macOS a 0.3 agent logs to its state folder (`~/.local/state/cubby/cubby.log`), not to
  `~/Library/Logs/cubby.log`, so while it runs `cubby log` from 0.3 shows only what launchd
  captured; read the state folder's log. This follows from the code (#27), not verified on a Mac.

### From 0.3 to 0.2

Follow the steps below with `@v0.2.0`; the recorded options pass unchanged to 0.2's
`cubby install`, which has the same flags. A config written by 0.3's `cubby init` has a
`late_content_patterns` list under Invoices, which 0.2 refuses:
`cubby: config error: unknown key 'late_content_patterns' in category 'Invoices'`. Keep a copy of
the config, then delete that list (from `late_content_patterns = [` to its closing `]`) before
running 0.2; restore the copy when rolling forward. Without the list, 0.2 files those invoices by
type (`Documents`) instead of by content.

0.2 ignores `XDG_CONFIG_HOME`: it reads only `~/.config/cubby/config.toml` or `$CUBBY_CONFIG`.
If `XDG_CONFIG_HOME` is set, 0.3 keeps its config under it, and 0.2 would sort silently with
the packaged defaults (their source folder and categories). Before running 0.2, export
`CUBBY_CONFIG="$XDG_CONFIG_HOME/cubby/config.toml"` (and pass it to the agent's environment), or
copy the config to `~/.config/cubby/config.toml`. 0.2 also has no `cubby log`: read its
log file directly. The 0.2 agent logs to its state folder on both platforms
(`~/.local/state/cubby/cubby.log`, or under `CUBBY_STATE_DIR` / `XDG_STATE_HOME` when set); on
macOS a manual 0.2 run logs to `~/Library/Logs/cubby.log`.

Compatibility, measured in the rollback rehearsal of 2026-09-28 (0.3 to 0.2 and back, in a
throwaway home, `docs/audits/2026-09-28-rollback-0.3.md`): 0.2 lists and undoes runs made by 0.3,
and 0.3 lists and undoes runs made by 0.2. With `XDG_CONFIG_HOME` unset, the config key above is the only difference found.

### From 0.2 to 0.1

Record the agent's options, and remove the agent **before** replacing the package:

```sh
grep ^ExecStart ~/.config/systemd/user/cubby.service                                     # Linux
plutil -extract ProgramArguments json -o - ~/Library/LaunchAgents/com.cubby.agent.plist  # macOS
cubby uninstall
pipx install --force "git+https://github.com/DeharengOlivier/cubby.git@v0.1.0"
# without pipx: ~/.local/share/cubby/venv/bin/pip install --force-reinstall "git+https://github.com/DeharengOlivier/cubby.git@v0.1.0"
cubby --version
cubby install <the recorded options>   # only when you want the old version to sort
```

Uninstall first because a 0.1 agent cannot start from a 0.2 unit: it rejects
`--wait-for-source` and restarts in a loop. The options to pass to `cubby install` are the
flags after `watch --wait-for-source`, without `--month-style` and `--month-lang`, which 0.1
also rejects. For example `ExecStart=... "watch" "--wait-for-source" "--delay" "0" "--interval" "1s"`
becomes `cubby install --delay 0 --interval 1s`.

**The 0.1 agent journals nothing**: what it moves can be undone by no version, and is listed only
in `~/Library/Logs/cubby.log`. If undo matters, run 0.1 by hand (`cubby run`, which journals)
instead of reinstalling its agent.

**0.1 has no pause, no `history`, no `log` and no `undo --run`.** A `cubby pause` set under 0.2
is ignored by a 0.1 agent, which starts moving files again at once: that is why the agent is
uninstalled, not paused, before rolling back. 0.1 writes its log to `~/Library/Logs/cubby.log`
on every platform, and its unit has no 60-second stop grace.

Compatibility, measured in the rollback rehearsal and the runbook drill of 2026-09-28 (0.2 to
0.1 and back, in a throwaway home):

- Cubby 0.2 reads journals written by 0.1.
- Cubby 0.1 cannot read the 0.2 journal format: while the last journal line comes from 0.2,
  `cubby undo` in 0.1 fails with `KeyError: 'moves'`. It changes nothing (the journal file was
  byte-identical afterwards). Runs made by a manual 0.1 `cubby run` after the rollback undo
  normally once the last journal line is theirs; while it is still from 0.2, 0.1 `cubby undo`
  keeps failing with that error.
- Rolling forward to 0.2 again undoes the 0.2 runs as before.
- These hold only when neither `XDG_STATE_HOME` nor `CUBBY_STATE_DIR` is set. 0.1 always uses
  `~/.local/state/cubby`, including when the 0.2 unit sets `CUBBY_STATE_DIR`. Then 0.1 sees none
  of the 0.2 runs (its `cubby undo` says `nothing to undo`), and the runs 0.1 makes go to a
  journal 0.2 never reads: undo them in 0.1 before rolling forward, or afterwards with
  `CUBBY_STATE_DIR=~/.local/state/cubby cubby undo`.

So **undo the 0.2 runs you want reverted before rolling back**, or roll forward to undo them
later.

## 5. Remove cubby completely

First make sure the agent is gone. Deleting the state folder while an agent still runs lifts
its pause and takes away its journal.

```sh
cubby uninstall              # must exit 0; if not, follow section 1 and start again
cubby status                 # must say "not installed", not "... cubby (pid N) is still sorting"
```

Only then:

```sh
pipx uninstall cubby-sort    # pipx install; otherwise: rm -rf ~/.local/share/cubby/venv ~/.local/bin/cubby
rm -rf "${CUBBY_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/cubby}" ~/.local/state/cubby \
       "${XDG_CONFIG_HOME:-$HOME/.config}/cubby" ~/.config/cubby ~/.cubby.toml ${CUBBY_CONFIG:+"$CUBBY_CONFIG"} ~/Library/Logs/cubby.log*
rm -rf ~/cubby-evidence-*    # once the incident is closed: section 2's copies list your downloads
```

From a checkout, `./uninstall.sh` runs `cubby uninstall` and removes the program. From 0.3.0
it stops without removing anything when `cubby uninstall` reports that the agent could not be
stopped (exit 1), and removes a broken install whose `cubby` cannot even start, with a
warning; `./uninstall.sh --force` removes cubby in every case. Earlier scripts removed the CLI
even when the agent was still running. Sorted files stay where they are; cubby never deletes a file except
an opt-in, byte-identical duplicate (`dedupe = true`), and that is journaled.

## 6. A state file is damaged

Copy the state folder first (section 2), then:

- A damaged line in `journal.jsonl` or `runs.jsonl` is skipped: `history`, `status` and `undo`
  keep working with the other lines. Do not repair the journal by hand.
- An unreadable `paused.json` counts as a pause (cubby moves nothing when it cannot tell);
  `cubby status` says so, and `cubby resume` clears it.
- A damaged `heartbeat.json` shows `last pass never` until the agent's next pass rewrites it.

## 7. Report it

Open an issue with the output of `cubby status --json`, `cubby history --json` and the
relevant `cubby log --run ID` lines. Together they contain folder paths and file names:
remove the ones you do not want to share. For a security problem, open a
[private advisory](https://github.com/DeharengOlivier/cubby/security/advisories/new) instead
of a public issue.

## 8. Review the error groups on a schedule

Failures are grouped by kind of error, with the versions that hit them, in the run ledger
(`runs.jsonl`) and in `cubby status`. Nothing sends them off the machine, so nobody sees them
unless someone looks. This is the look.

**Cadence.** Once a week while the agent is installed, and once after every upgrade, after
the agent has run for a day on the new version. The owner is the maintainer (see the top of
this file). Put it in a calendar: nothing in cubby reminds anyone.

**What to read, in this order.**

```sh
cubby status             # "last 24 h": runs, moves, failures; each error group with its count,
                         # last seen, up to a few file names and the cubby versions that hit it
cubby doctor             # platform, service backend, config in use, extraction support,
                         # notifications; a converter that is missing shows here
cubby log --warnings     # the warning and error lines behind the groups (add --run ID for one run)
```

`cubby status` reads the last 24 hours, so a weekly look at it alone misses six days. Also read
`cubby log --warnings` back to the previous review, and `cubby history` for moves you did not
expect.

**How to classify each group.**

- A known cause that needs nothing (a file still being written, a name that is taken):
  record it as known, with the kind of error.
- A new kind, or a known kind whose count grew, or one that appears only on the newest
  version: open an issue with the output of section 7, and record the issue number.
- A kind that comes with `content unreadable for N`: a converter is broken or missing
  (`cubby doctor` shows which). Fix the converter or accept the loss of content-based sorting,
  and say which.
- A failure that left a file without its journal line, or `cubby status` reporting a pending
  intent that does not settle on the next pass: treat it as an incident and start at section 3.

**What to record.** One line per review in the table below, in a pull request or a commit:
date, cubby version, what was read, the groups seen (kind and count) or "none", and the action
taken (known, issue number, incident). An empty review is recorded too: it is the evidence
that the look happened. A review that finds the log unreadable or `cubby status` unable to
run is itself a finding, and goes to section 7.

| Date | Version | Read | Groups seen | Action |
|---|---|---|---|---|
| (no review recorded yet) | | | | |
