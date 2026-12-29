# Threat model

Reviewed 2026-12-29 against `SECURITY-CHECKLIST.md` section 1 (standards 2026-11-23.1), for
cubby 0.5.0. The previous review, 2026-09-28, predates the write-ahead journal; the sections
"Write-ahead journal" and "Residual risks" below are new. Revisit at each release that adds an
entry point, a dependency that parses files, or a new kind of side effect.

## What cubby is

A command-line tool and a per-user background agent (launchd on macOS, systemd on Linux) that
moves the files of one folder (default `~/Downloads`) into category subfolders of that same
folder. It runs as the logged-in user, holds no credentials and makes no network calls.

## SEC-01-001: sensitive data it handles

| Data | Where | Why it matters |
|---|---|---|
| The user's downloaded documents (invoices, bank statements, contracts, CVs) | the watched folder | personal and financial content; read for classification, never copied elsewhere |
| File names and paths of past moves | undo journal and run ledger under `~/.local/state/cubby/` | reveals what the user downloaded; created with owner-only permissions |
| Intents: the source and destination of a move announced before it is made, with the source's identity (device, inode, size, modification time) | the same journal, and the two marks beside it (`journal.jsonl.clean`, `journal.jsonl.compacted`: a size and an inode, no path) | same sensitivity as the paths above; written with the same owner-only mode (`tests/test_journal_recovery.py::test_the_journal_is_readable_by_its_owner_only`) |
| Activity log | platform log folder (see `docs/configuration.md`) | same as above |

## SEC-01-002: users and privileges

One actor: the local user who installs cubby. Cubby never elevates privileges, never runs as
root by design and refuses a filesystem root or the home directory as its source.

## SEC-01-003: exposed interfaces

None on a network. The interfaces are the command line, the config file and the files that
arrive in the watched folder.

## SEC-01-004: external systems trusted

| System | Trust placed in it |
|---|---|
| `launchctl`, `systemctl --user` | register and run the agent; failures are reported, not assumed away |
| `pdftotext`, `textutil`, `antiword`, `catdoc` (optional) | convert an untrusted file to text; resolved to an absolute path, run as an argument list with a timeout |
| `pypdf`, `python-docx`, `openpyxl` (optional) | parse untrusted files; version-locked in `uv.lock`, scanned by `pip-audit` in CI |
| PyPI and GitHub Actions | supply the dev toolchain; locked by hash and pinned by commit SHA |

## SEC-01-005: secrets

None. Cubby has no credential, token or key. The CI uses only the ephemeral `GITHUB_TOKEN`,
restricted to `contents: read` except in the release job, which needs `contents: write` to
publish a release.

## SEC-01-006: where untrusted data enters

| Entry | Untrusted part | Control |
|---|---|---|
| Files in the watched folder | name, extension, bytes | names are only ever used as one path component inside the watched root; shown to a person, and in `--json` outputs, with terminal controls and bidi characters escaped, and markup-escaped in a `notify-send` body; content is read through bounded extractors (size ceiling, byte window, timeout, child process for in-process parsers); nothing is executed |
| Config file (`~/.config/cubby/config.toml`) | trusted as the user's own, like a shell script (see `SECURITY.md`) | every value validated at load; category names are single path components; regex compiled at load |
| Command-line flags | the user's own input | parsed by the same validation as the config |
| Undo journal and run ledger | written by cubby, readable by the user | versioned schema; a damaged line is skipped, never executed; undo only moves inside recorded paths |
| Intent lines read back by recovery | the journal can be edited by the user, or damaged by a crash | recovery never trusts a line to act: it looks at the files, and an intent it cannot tell is withdrawn (see "Write-ahead journal") |
| The two marks beside the journal | a stale or edited mark | a mark names the journal by its inode and cannot exceed its size; a bad one costs a longer read, never a missed intent |

## SEC-01-007: operations with major impact if hijacked

| Operation | Impact | Barrier |
|---|---|---|
| Moving a file | a file ends up somewhere unexpected | destination re-checked inside the watched root before every write (`resolve_inside`), no-clobber move, intent flushed to disk before the move and a journal line after it, so undo can always find it |
| Recovery finishing a half-made move | removes one name of a file | only when both names lead to the same file (same device and inode), the one case of a deletion by recovery; every other settlement writes a journal line and touches no file |
| Deleting a duplicate (opt-in `dedupe`) | loss of a copy | only byte-identical files (SHA-256), journaled so undo restores it |
| Writing the service unit | a command runs at every login | arguments quoted for the service manager, absolute paths, written only on explicit `cubby install` |
| Running an extractor | code execution through a converter bug | optional, absolute path, no shell, timeout, file size ceiling |

## Security invariants (tested)

- Cubby never writes outside the watched folder, apart from its own state folder and log
  (`tests/test_containment.py`, property tests in `tests/test_properties.py`).
- Every move of every run, manual or agent, can be undone (`tests/test_undo_everything.py`,
  `tests/test_agent_journey.py`).
- A path from the config reaches the service manager as one argument, whatever it contains
  (`tests/test_service_boundary.py`: spaces, `%`, `$`, backslashes, newlines).
- A crafted document cannot stall or exhaust the agent: parsers run in a child process with a
  memory ceiling and a timeout, files past a size ceiling are not read
  (`tests/test_extraction_bounds.py`, `tests/test_parser_isolation_and_journal_hardening.py`).
- A downloaded `.py` file is never imported by a parser child (`tests/test_parser_isolation_and_journal_hardening.py`), nor by the converter check of `doctor` and `status` run as `python -m cubby` from that folder (`tests/test_agent_report_and_unit_fallback.py`).
- A file name with any character the filesystem allows, including Unicode line separators and
  (on Linux) bytes that are not valid UTF-8, keeps an undoable journal entry and is reported
  without crashing (`tests/test_properties.py`, `tests/test_undo_everything.py`).
- A file name cannot drive the terminal or a notification: control (C0, DEL, C1) and bidi
  characters are shown as escapes in every human output, `&`, `<` and `>` are escaped in a
  `notify-send` body, and every `--json` output writes those characters as `\uXXXX` escapes
  (`tests/test_terminal_escape.py`). A new output cannot skip the escaping: the escapers
  return a `Shown` type that `kv` and the renderers require (mypy strict), and an AST check
  fails CI on any `print`, stream write, exit message, `Shown(...)` or argument to a
  `Shown` parameter whose text it cannot trace to an escaper, a literal or a number
  (`tests/test_output_escaping.py`); `# type: ignore` and `typing.cast` are refused in the
  source, so mypy cannot be told to look away.
- No network access: the test suite runs with sockets disabled (`tests/conftest.py`).

## Write-ahead journal (0.5)

Before 0.5 the sorter moved a file and then wrote its journal line. A process killed between
the two (SIGKILL, power loss) left a moved file that `cubby undo` knew nothing about. The
sorter now announces a group of moves (up to 64 files or one second) as `intent` lines,
flushes them with one `fsync` before the first move, then moves each file and writes its
`move` line. Recovery (`src/cubby/app/recovery.py`) settles every intent that nothing completed,
at the start of each agent pass and of every `cubby undo`.

### New assets

- The `intent` and `void` lines of the journal (format in `src/cubby/adapters/journal.py`).
  An intent is the proof that a move was meant; losing one is the failure this feature
  prevents, so it is flushed (file and, when the journal is new, its folder) before any file
  moves.
- The source identity recorded in an intent: the evidence recovery uses to tell the moved
  file from a look-alike.
- `journal.jsonl.clean` (how far the journal is known to hold no unresolved intent) and
  `journal.jsonl.compacted`. Both are advisory.

### Trust boundaries

| Boundary | What crosses it | What holds it |
|---|---|---|
| Sorter to journal | the intent, durable before the first rename | `append_lines_durable`; if it fails, none of the group is announced and the moves are made all the same with a warning (a journal that cannot be written must not stop the sort), and the pass is not marked clean |
| Journal to filesystem (recovery) | a recorded path and identity, read back after a crash | the filesystem is the authority: recovery acts only on what `lstat` shows, treats a symlink or a directory at the destination as not the file, and never moves a file back |
| Journal to older readers | new record kinds | 0.3 and 0.4 skip a line whose `op` they do not know and read the completed moves (`tests/test_write_ahead.py`, older-reader tests) |
| Recovery to the clean mark | "everything before this offset is resolved" | the mark carries the journal's inode and a size no larger than the file; compaction keeps a run that holds an unfinished intent |

### Crash windows

| Cut between | Left on disk | Recovery |
|---|---|---|
| intents written and the first rename | intents, files at their source | the source is there: each intent is voided, nothing moved |
| two renames of a group | some files moved, some not | the moved ones are recorded and become undoable, the others are voided |
| a rename and its `move` line | file at the destination, an intent with no completion | the identity recorded matches: the move is recorded, and `cubby undo` puts it back |
| a hard link and the unlink of the source (same disk) | both names lead to one file | the move is finished (the source name is removed), then recorded |
| an intent and nothing else, the file deleted by the user | neither name | withdrawn, nothing to put back |
| the deletion of a duplicate (`dedupe`) and its line | the kept copy stands, the source is gone | recorded as a `dedupe` only if a regular file of the size the source had stands at the kept name; a source still there means nothing happened |
| a torn last line | a line without its newline | the next append ends it first, so no new line is lost with it |

A kill leaves the page cache intact, so `tests/test_crash_window.py` proves the order of the
steps with real killed processes (`os._exit` and SIGKILL), not that the disk kept the
intents; the fsync before the first move is pinned by a separate test.

### Residual risks

1. **An intent with no readable identity is never taken as moved.** The sorter reads the
   source's identity again right before the flush, so a file written to since its plan still
   matches. If that read fails (`identity` returns None), the plan keeps the identity read at plan time and recovery
   still matches on it. Only an intent with no identity at all (both reads failed) cannot be
   told from a stranger: recovery withdraws it, and a file moved just before a crash is not
   undoable. The move line written after a normal move
   carries the identity read from the destination, and `cubby run` warns when that read fails.
   Accepted: it needs an unreadable `lstat` on a file cubby has just listed and a crash in the
   same group. Held by `test_an_intent_with_no_readable_identity_is_never_taken_as_moved`.
2. **A move across disks leaves hidden entries and depends on fsync.** A move across disks
   copies to a hidden `.cubby-partial-<hash>` name beside the destination, fsyncs the copy,
   renames it into place, fsyncs the folder, then deletes the source last. A cut at any point
   leaves the original whole and never a truncated file under a real name. A `.placed`
   marker vouches that a destination is the copy this move made: recovery removes an orphan
   partial while the source stands, and finishes the move (deletes the source) only when the
   marker exists and every source entry is held byte for byte in the copy. Residuals:
   (a) a hidden `.cubby-partial-*` or `.placed` entry can stay in a category folder after a
   crash until the next pass or `cubby undo`, and a partial stays if the original is gone;
   (b) on a mount that ignores fsync, or after a power loss, the order of the writes is not
   guaranteed, and no power loss was tried on real hardware; (c) a source edited between its
   plan and the crash is not finished, so both copies are kept for the user; (d) if removing
   a source folder fails after the copy, a partial source stays beside a complete
   destination (as before); (e) a folder is placed with a rename, which fails on a non-empty
   destination but replaces an empty folder created in the same instant (a file is hard-linked
   into place and never overwritten; where links are unsupported it is a checked rename, with
   a small window); (f) an undo across disks is not journaled: a crash in it leaves, in the
   watched folder, a partial or a placed copy with its `.placed` mark while the filed copy is
   still whole. The next `cubby undo` of that entry removes the partial, and deletes the filed
   copy only if the file at the original name holds all of it byte for byte (else it keeps
   both and files a numbered name; the numbered names an undo would try are looked at too, so a crash while filing under `a (1).txt` is finished by the next undo); a crash in the middle of removing a filed folder leaves it
   changed, so that undo reports it as changed and leaves it for the user; (g) after a crash, recovery journals a copying move whose mark stands and whose source is gone only if what stands at the destination still has the planned size and time (two-second steps, for FAT) or is a folder, and the kind the intent recorded (file or folder, the optional `dir` field) must match what stands there; a folder cannot be matched more closely, so a foreign folder put at the name of a moved folder in that window is still taken as the copy, and so is a foreign folder at the name of a moved file when the intent predates the `dir` field (written before 0.5.2). Held by
   `tests/test_move_hardening.py` and `tests/test_cross_device_crash.py` (child process killed
   mid-copy and before the source delete, file and folder, exit and SIGKILL, then the next
   run and `cubby undo`) and `tests/test_cross_device_move.py`.
3. **Inode reuse across volumes.** Recovery matches on the inode, not the device (a mounted
   volume gets a new device number at every mount on macOS). On a move across disks the
   destination inode is a new one, so the match falls back to size and modification time with
   the source gone. A stranger of the same size and time at the destination name, with the
   source deleted by someone else, would be taken as the moved file and made undoable. Recovery
   records the identity it finds at the destination, so undo's own identity check passes: the
   worst case is that `cubby undo` moves that look-alike file back to the source name. Nothing
   is overwritten (undo refuses to clobber) and the move can be reversed by hand. Within one volume the inode
   test is stricter: for a stranger to carry the same inode, the source would have to be
   deleted and its inode number reused at exactly that destination name inside the crash
   window. Held by `test_a_look_alike_at_the_destination_is_not_the_file_while_the_source_stands`,
   `test_a_stranger_at_the_destination_with_the_source_gone_is_not_taken_as_moved` and
   `test_a_new_file_reusing_the_name_is_not_taken_for_a_modified_one` for strangers of a
   different size or time, or with the source still present. The residual case itself (same
   size and time, source gone, across disks) is not held by a test.
4. **A journal that cannot be written does not stop the sort.** Files move with a warning and
   the run is not marked clean; a crash in that state is the pre-0.5 window.
   `test_a_journal_that_cannot_take_the_intents_does_not_stop_the_sort`.
5. **`cubby history` does not list a run cut by a crash**, because the run has no ledger
   record; `cubby undo` finds it. A display gap, not a data loss.

### Invariants and the tests that hold them

- Intents are on disk before the first move of their group, and one flush covers a group
  (`tests/test_write_ahead.py::test_intents_are_fsynced_before_the_first_move`,
  `test_a_pass_flushes_once_per_group_of_moves`, `test_a_slow_group_is_flushed_after_the_time_bound`).
- After a kill at any point of a sort, `cubby undo` restores exactly the files that moved
  (`tests/test_crash_window.py`, `test_write_ahead.py::test_after_any_crash_undo_restores_exactly_the_files_that_moved`).
- Recovery is idempotent and one intent that cannot be settled does not stop the others
  (`test_recovery_is_idempotent`, `test_one_unreadable_intent_does_not_stop_the_others`,
  `test_every_intent_that_cannot_be_told_is_counted_and_reported`).
- Recovery never records a stranger as the moved file, and never deletes a duplicate's only
  copy (`test_another_file_at_the_destination_is_not_taken_for_the_moved_one`,
  `test_a_directory_at_the_destination_is_not_a_moved_file`,
  `test_a_duplicate_is_not_deleted_when_the_kept_copy_was_replaced_by_one_of_equal_size`,
  `test_a_dedupe_whose_destination_is_not_the_kept_copy_is_not_recorded`).
- A move that fails withdraws its intent; a name taken after the plan is replanned and
  announced before it is made (`test_a_failed_move_withdraws_its_intent`,
  `test_a_name_taken_after_the_plan_is_replanned_and_announced_first`).
- The clean mark and compaction cannot hide an unfinished intent (`test_a_stale_mark_is_ignored`,
  `test_a_mark_for_a_replaced_journal_is_not_trusted`,
  `test_a_compaction_keeps_a_run_with_an_unfinished_intent`).
- Older readers still read the journal (`test_older_readers_ignore_intents_and_see_the_completed_moves`,
  `test_an_older_undo_still_works_on_a_journal_with_intents_and_voids`).
