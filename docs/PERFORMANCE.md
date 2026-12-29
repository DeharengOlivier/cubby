# Performance and capacity

What sorting costs, how it grows with the size of the folder, where it stops being
comfortable, and what to change then. Re-run with `benchmarks/bench_sort.py`; latency
percentiles with `benchmarks/latency.py` (section "Latency percentiles").

## Method

- `python benchmarks/bench_sort.py 1000 10000 20000 --repeat 5` and
  `python benchmarks/bench_sort.py 200000 --repeat 3`, at commit `f816371`, 2026-09-28
  (the section "Memory of one pass" below has its own method, from 50 000 to 400 000 files).
- Each repetition runs in a fresh process on a fresh folder of settled `.pdf` files, with
  content reading off, and with the undo journal and the run ledger the agent writes: the
  cost measured is the agent's.
- Three timings per repetition: **plan** (nothing moved), **apply** (one pass moving every
  file), and **idle** (the next pass, once the folder is sorted: what the agent pays at every
  interval in the steady state). Apply is also measured in CPU time of the process.
- Reported: the median and the slowest repetition. With 3 to 5 samples a p90 or p99 is the
  slowest sample, so it is reported as such rather than under a percentile's name.
- Machine: Linux 6.8, AMD EPYC (12 vCPU), 47 GB RAM, ext4 on a virtual disk, Python 3.11.16.
  The machine was shared with other workloads (load average 17 to 20 during the runs), so
  the wall-clock columns carry contention; the CPU column is the steadier one.

## Results

The table of 0.3.0, kept as the record it was. Its memory column is the peak of one process
that planned, then applied, then idled, with the plan's list still held during the apply;
the next section measures the pass alone.

| Files | Plan | Apply | Apply CPU | CPU per file | Idle pass | Peak memory |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 0.06 / 0.08 s | 1.12 / 1.29 s | 0.72 / 0.73 s | 721 us | 0.00 / 0.00 s | 1 MB |
| 10,000 | 0.43 / 0.74 s | 7.94 / 15.45 s | 5.98 / 7.74 s | 598 us | 0.00 / 0.00 s | 14 MB |
| 20,000 | 0.96 / 1.06 s | 15.07 / 18.48 s | 11.08 / 11.82 s | 554 us | 0.00 / 0.00 s | 29 MB |
| 200,000 | 12.91 / 12.92 s | 141.16 / 166.70 s | 124.57 / 134.07 s | 623 us | 0.01 / 0.01 s | 528 MB |

Median / slowest. The 200 000 row is ten times the largest size tested before (audit 1 went
to 20 000).

Reading the undo journal, which `cubby history` and `cubby undo` do, measured separately
(`journal_probe2`, method below) on a journal of 2 000 runs of 100 moves still to undo
(200 000 moves, 29.9 MB), CPU time, median / slowest of 5:

| Command | Before (0.2.0) | After |
| --- | ---: | ---: |
| `cubby history` | 6.42 / 6.58 s | 1.58 / 1.59 s |
| `cubby undo` (latest run with something left) | 6.20 / 6.76 s | 1.48 / 1.53 s |
| `cubby undo --run ID` | 5.97 / 6.47 s | 1.29 / 1.39 s |

Before, every command built an entry, with two `Path` objects, for each of the 200 000 moves
(65% of the time, per the profile). Now each line is validated once into plain fields;
`history` only counts them, and `undo` builds the entries of the one run it reverts. A
property test checks that every read answers exactly what the reader of 0.2.0 answered,
damaged lines included, against a frozen copy of that reader (`tests/test_journal_reads.py`,
`tests/journal_reference.py`). The probe writes the journal directly, then times
`recent_runs`, `Journal.last_pending_run` and `Journal.run` in one process.

Peak memory (`tracemalloc`) on the same journal: `cubby undo` 200 MB before, 126 MB after;
`cubby undo --run ID` 200 MB before, 89 MB after. The full read (`Journal.runs`, which no
command uses any more) went from 200 MB to 254 MB, as it now holds the raw fields before
building the entries.

## Memory of one pass

Audit 3 (PRF-04, SCL-02) found the memory of one pass unbounded: about 2.6 KB per file, and a
breaking point near 400 000 files at 1 GB that was extrapolated, not measured.

**Method.** `python benchmarks/bench_sort.py 50000 100000 200000 --repeat 3` and
`python benchmarks/bench_sort.py 400000 --repeat 1`, the same harness run against 0.3.0
(`b6dd32b`, before) and against this change (after), 2026-09-28. The harness now measures
the plan and the agent's pass in two processes of their own, each on a fresh folder: the
memory a plan frees stays resident and would be reused by a pass run after it, hiding what
the pass needs. The pass is the agent's own (`Watcher`, one cycle, journal and ledger), not
`sort_once`. Memory is the growth of the peak resident set (`ru_maxrss`) over the process
before the phase, the largest of the repetitions. Same machine as above; load average 19 to
42 during these runs, from other workloads and, for part of them, from the other benchmark
running beside it, so the wall-clock columns are noisy and the CPU column is the one to
compare.

**Where the memory was.** `tracemalloc` over one pass of 50 000 files, grouped by the cubby
line that allocated it (`python benchmarks/profile_pass.py 50000`):

| Held by | 0.3.0 | After |
| --- | ---: | ---: |
| outcome of every file, kept to the end of the pass (`SortOutcome`, its destination `Path` and its text, the rule text) | 33.8 MB (680 B a file) | none |
| folder listing held as `Path` objects, with the text each caches when stat'ed | 23.5 MB (490 B a file) | names only (72 B a file) |
| **traced peak of the per-file loop** | **58.1 MB** | **6.2 MB** |
| **traced peak while compacting the 21.7 MB journal**, what the loop left included | **121.8 MB** | **5.2 MB** |

In 0.3.0 compaction held the journal's whole text, its lines and every line's parsed fields
at once: 64 MB on top of the loop, three times the journal.

The outcomes were a little over a quarter of that peak, the listing a fifth; compaction, which
the audit did not name, was the largest single cost (half), and it grows with the journal (every
move still undoable), not with the pass.

**What changed.** The agent's pass hands each outcome to its caller and keeps counts
(`Sorter.sort_pass`, `PassTally`); the watcher gathers what its alerts need as files fail
(the first 1 000 names, how many are new, the first three to name). The listing is sorted as
names and each path made when its turn comes. Compaction streams the journal twice: a census
of sequence numbers per run, then the kept lines into the staged file.

**Before and after**, peak resident growth, largest of the repetitions:

| Files | Pass, 0.3.0 | Pass, after | Plan, 0.3.0 / after | Apply CPU per file, 0.3.0 / after |
| ---: | ---: | ---: | ---: | ---: |
| 50,000 | 130 MB | 6 MB | 66 / 66 MB | 860 / 647 us |
| 100,000 | 260 MB | 13 MB | 132 / 132 MB | 722 / 850 us |
| 200,000 | 522 MB | 26 MB | 264 / 264 MB | 726 / 901 us |
| 400,000 | 1,046 MB | 54 MB | 535 / 530 MB | 1,019 / 843 us |

After the change, at 1 000 and 20 000 files (5 repetitions), the pass holds under 1 MB and
4 MB. The 400 000 row is one real run on each side, not an extrapolation. It confirms the audit's
estimate for 0.3.0 (1 046 MB for one pass) and measures the new ceiling: 400 000 files moved
in one pass in 618 s of wall clock (337 s of CPU) holding 54 MB, then an idle pass of 0.01 s.

Rechecked after rebasing onto the terminal-escaping and extraction-failure changes (main at `1f092af`):
three passes of 200 000 files, run one at a time with `bench_sort.py --single-pass 200000`,
held 19.0, 18.9 and 20.2 MB (190 to 250 s of CPU, load average 27 to 85). The full harness
could not be used for that check: at a load average near 100 its per-repetition budget
(6 s per 1 000 files) ran out. The table above keeps the first measurement.

- The pass now costs about **135 bytes per file** (2.6 KB before): the sorted listing of
  names, which a pass must hold to go through the folder in order, and nothing per outcome.
  It is still linear, twenty times flatter: a million files would be about 135 MB
  (extrapolated, not measured).
- CPU per file is unchanged within the noise of this machine (722 to 1 019 us before, 647 to
  901 us after, at load averages of 19 to 42); the change adds no work per file.
- `cubby plan` and `cubby run` still hold every outcome, 1.3 to 1.4 KB per file, because they
  print every file, grouped by folder and sorted by name, which needs them all before the
  first line. Streaming that list would change the output, so it stays. They gain from the
  listing and compaction changes: `cubby run`'s path (`sort_once` applied, journal, ledger,
  then the rendered text) over 200 000 files, one run each, went from 515 MB to 275 MB.
  `plan` does not compact and lists the folder once, so its memory did not move.
- Compaction now holds the sequence numbers of the journal's runs, not its lines: 0.24 times
  the journal's size in the profile above, 0.37 in `test_compaction_memory_is_a_fraction_of_the_journal`
  (200 runs of 100 moves), where it held three to four times the journal.

The invariants are pinned in `tests/test_bounded_pass_memory.py`: the agent's pass never
holds more than the outcome being made; the ledger line, counts and alerts equal those built
from the full list; journal sequence numbers still count failed files; the listing order is
that of the sorted paths; compaction keeps exactly what 0.3.0 kept (property test against a
frozen copy, `tests/compaction_reference.py`), never reads the whole file, and stays under
half the journal's size; a pass of 2 000 files stays under 300 bytes a file.

## What the numbers say

- **Apply is linear**: 0.55 to 0.72 ms of CPU per file at every size, one link, one unlink,
  one appended journal line and a few stats per file. There is no quadratic step.
- **The steady state is free**: once the folder is sorted, a pass costs a directory listing
  of the top level only (10 ms at 200 000 files, which sit in category folders the
  scan does not enter).
- **Memory of the agent's pass is small and linear**: about 135 bytes per file (54 MB at
  400 000 files, measured), the sorted listing of names. It was 2.6 KB per file in 0.3.0
  (section above). `plan` and `run`, which print every file, hold 1.3 to 1.4 KB per file.

## A defect this benchmark found

The first run of this benchmark showed an idle pass of **11.9 s at 200 000 files** (0.00 s at
20 000). A profile at 60 000 files put 6.8 s of the 6.9 s pass in journal compaction: past
5 MB, every pass re-read the whole journal to drop runs, and dropped nothing because every
entry could still be undone. The agent would have spent 12 s of every 30-second interval
doing nothing. Compaction now waits until the journal has doubled since its last attempt
(`Journal.compact`, test `test_a_journal_that_cannot_shrink_is_not_reread_every_pass`); the
idle pass at 60 000 files went from 6.89 s to 0.001 s, and at 200 000 from 11.9 s to 0.01 s.

## Re-measured on 0.5.2

The 0.3.0 table above is kept as the record it was. Re-run on 0.5.2 (`44d955b`) on the CI
VM, 2026-12-29: `python benchmarks/bench_sort.py 1000 20000 --repeat 5` and
`python benchmarks/bench_sort.py 200000 --repeat 3`, `nice -n 10`, Linux, 16 cores, Python
3.12.3, load average 6 to 9 (the 0.3.0 runs had 17 to 20). Median / slowest.

| Files | Plan | Apply | Apply CPU | CPU per file | Idle pass | Plan memory | Pass memory |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 0.03 / 0.03 s | 0.24 / 0.24 s | 0.15 / 0.15 s | 149 us | 0.00 / 0.00 s | 1 MB | 0 MB |
| 20,000 | 0.64 / 0.65 s | 6.08 / 6.22 s | 3.53 / 3.72 s | 177 us | 0.00 / 0.00 s | 20 MB | 5 MB |
| 200,000 | 7.64 / 7.73 s | 63.92 / 85.42 s | 37.16 / 50.88 s | 186 us | 0.00 / 0.00 s | 208 MB | 26 MB |

CPU per file is about a quarter of the 0.3.0 figure (554 to 721 us). The machine, its load,
the Python version and the code all differ from the 0.3.0 runs, and this run did not isolate
which one matters, so the drop is a measurement of this machine and not a claimed speed-up.
The memory of the agent's pass (26 MB at 200 000 files) matches the bound pinned by
`tests/test_bounded_pass_memory.py`. The 400 000 file run and the latency percentiles were
not repeated on 0.5.2; their sections keep their own dates.

## Latency percentiles

The sections above give the median and the slowest of a handful of runs. This one measures
how the wait is spread, on the paths someone waits on, over samples large enough for a
percentile: `python benchmarks/latency.py` (defaults below), smoke-tested by
`tests/test_latency_benchmark.py`.

**Method.**

- **move**: one file of the agent's pass, from the outcome of the file before to its own
  (eligibility, classification, the move and its journal line), stamped with
  `time.perf_counter_ns` inside the real `Watcher` pass. The first file of each pass is left
  out, its interval also holds the folder listing. 30 passes of 1 000 files: 29 970 moves.
- **pass** and **idle pass**: one pass of the agent (lock, journal, ledger, compaction,
  heartbeat) over a fresh folder of 1 000 settled `.pdf` files, each in a process of its
  own, then the next pass once the folder is sorted. 30 of each. As in `bench_sort.py`, the
  agent is built without its file log, so the log line per move is not in these two rows
  (it is in `cubby run`).
- **cubby COMMAND**: the wall time of the command as typed, `python -m cubby ...`, each of
  the 50 invocations a fresh process (interpreter start and imports included;
  `cubby --version` is that floor). The state is a full one: a ledger at its 2 000-run
  limit, a journal of 50 000 moves still undoable (500 runs of 100, 10.4 MB), a folder of
  1 000 files, and the default categories. The commands take turns in each round, so a
  change of load spreads over all of them; each round starts from a copy of the same state,
  and `run` is followed by the `undo` that puts the folder back. `explain` is asked about one
  file of the folder; `status` finds no agent installed.
- Percentiles are nearest-rank. Below 100 samples a p99 is the maximum (the rank rounds up
  to the last sample): the p99 of the passes and of the commands is their slowest run, and
  only the move row has a p99 of its own. The p95 of those rows rests on few samples too: it
  is the 2nd slowest of 30 (rank 29) and the 3rd slowest of 50 (rank 48).
- Every child runs with `HOME`, `CUBBY_STATE_DIR`, `CUBBY_CONFIG` and `TMPDIR` in a
  throwaway folder, and without any `XDG_*` or other `CUBBY_*` variable.
- Conditions, as the script records them: AMD EPYC (12 vCPU), 47 GB RAM, Linux 6.8.0,
  Python 3.11.16, ext4, cubby 0.4.0, 2026-09-28: the measured `src/` is exactly tag `v0.4.0`
  (`git diff v0.4.0 -- src` is empty), with `benchmarks/latency.py` as committed in the pull
  request that added this section (the script printed `8634d6e-dirty`, a branch commit
  later rebased; only the changelog was being edited during the run). The machine was shared: load average 21.0 to 25.9 in
  run 1 and 22.7 to 26.9 in run 2 (1, 5 and 15 minutes, before and after), on 12 CPUs. Two
  full runs, one after the other; run 1 took 7 min 40 s, the duration of run 2 was not
  recorded.

**Budgets**, at p95, set before measuring:

- one move, 10 ms: a first pass of 1 000 files then ends within 10 s. Its CPU cost is about
  0.6 ms (section "Results"); the rest is room for the disk and a busy machine.
- a pass of 1 000 files, 10 s: a third of the default 30-second interval, and the pass holds
  the lock a manual command waits behind.
- an idle pass, 100 ms: paid every interval, forever; under 0.4% of 30 s.
- `status`, `history`, `explain FILE` (and the `--version` floor), 1 s: the usual limit for a
  reply to feel immediate, and these are the commands asked "what happened?".
- `plan` of 1 000 files, 2 s: it lists all of them, and is read, not waited on repeatedly.
- `run` and `undo` of 1 000 files, 5 s: a manual one-off on a large folder, 5 ms a file.

**Results**, milliseconds unless marked, first run; the last column is the p95 of the second
run, as a check of how much the load moves it:

| Path | n | p50 | p90 | p95 | p99 | max | p95 budget | Met | p95, run 2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: |
| move | 29,970 | 0.50 | 2.00 | 5.19 | 16.13 | 125.47 | 10 | yes | 8.37 |
| pass, 1 000 files | 30 | 1.32 s | 1.97 s | 2.32 s | 2.85 s | 2.85 s | 10 s | yes | 2.74 s |
| idle pass | 30 | 0.84 | 1.77 | 4.48 | 5.04 | 5.04 | 100 | yes | 39.2 |
| `cubby --version` | 50 | 232 | 343 | 388 | 579 | 579 | 1 000 | yes | 651 |
| `cubby status` | 50 | 279 | 407 | 439 | 875 | 875 | 1 000 | yes | 695 |
| `cubby history` | 50 | 821 | 1 040 | 1 140 | 1 350 | 1 350 | 1 000 | **no** | 1 736 |
| `cubby explain FILE` | 50 | 248 | 333 | 392 | 618 | 618 | 1 000 | yes | 724 |
| `cubby plan` | 50 | 410 | 537 | 604 | 669 | 669 | 2 000 | yes | 1 043 |
| `cubby run` | 50 | 3.62 s | 4.82 s | 5.68 s | 7.13 s | 7.13 s | 5 s | **no** | 6.60 s |
| `cubby undo` | 50 | 1.74 s | 2.21 s | 2.84 s | 3.32 s | 3.32 s | 5 s | yes | 3.65 s |

**What they say.**

- A move is half a millisecond at the median; the tail is the machine, not the file: p99
  16 to 25 ms and a slowest of 125 to 217 ms, on files that are all alike. A whole pass of
  1 000 files stays under 3 s at p99, and the steady state under 50 ms.
- Interpreter start and imports are most of an interactive command: `--version` alone is
  230 to 320 ms at the median, `status` and `explain` add 16 to 99 ms to it at the median.
- Load moves the tails a lot: the same code measured a p95 up to 1.7 times higher in the
  second run (load 22.7 to 26.9 instead of 21.0 to 25.9). A budget met in one run and missed in the
  other would be a noisy verdict; the two missed below are missed in both.

**Findings** (measured, not optimized here):

- **`cubby history` misses its budget with 50 000 undoable moves**: p95 1.14 and 1.74 s,
  median 0.82 to 1.06 s, against 0.28 to 0.42 s for `status`, which reads the same ledger.
  What `history` adds is reading the whole 10.4 MB journal to tell which runs are undone:
  the "Reading a large journal" limit below, now with its percentiles.
- **`cubby run` of 1 000 files is 2.7 times the agent's pass over the same number** (median
  3.62 s against 1.32 s) and misses its 5 s budget (p95 5.68 and 6.60 s). The probe
  `python benchmarks/run_journal_cost.py` (defaults: the same state, 10 rounds), run once
  on the same `src/` (tag `v0.4.0`) in a throwaway `HOME`, load 31.6 before and 24.2 after, says where the
  difference goes. Its output, whole:

  ```text
  cubby run of 1000 files, journal of 50000 moves (10.4 MB), 10 rounds:
    journal as built: median 5.92 s, slowest 7.28 s
    journal removed: median 4.37 s, slowest 5.70 s
  one cubby run under cProfile, cumulative:
    the pass (sort_pass): 5.62 s
    journal compaction (Journal.compact): 1.99 s
    the moves (move_into): 1.79 s
    the log line per move (logging.log): 0.58 s
  ```

  The load was higher than during the latency runs, so every figure is higher than in the
  table above; compare them to each other. The journal adds 1.55 s at the median, and
  compaction is about a third of the profiled pass: one read of the 51 000 lines that
  parses each twice (once for its run, once for its fields), to keep them all, since every
  move is still undoable. The log line written per move (which the agent rows above leave
  out) is a tenth.

  The compaction is the one that is not the file's own cost. The agent tries it again only
  once the journal has doubled since its last attempt (section "A defect this benchmark
  found"), but that memory lived in the process: every `cubby run` started without it, so
  past 5 MB each run re-read a journal it could not shrink. **Fixed after this measurement**
  (section "Compaction remembered across processes" below).
- **`cubby history` misses its budget only under load.** On an idle 8-CPU machine its p95
  is 0.27 to 0.30 s (see the section below), not 1.14 to 1.74 s. A profile of one `history`
  puts 0.39 of its 0.52 s (profiled) in `_group`, which parses and validates each of the
  50 000 journal lines once: pure CPU, linear in the journal. With 24 busy processes on 8
  CPUs the same `history` takes a median 1.32 s and p95 1.56 s (1.37 and 1.60 s after the
  fix below, which does not touch it), and `status` 0.56 s: the miss is a CPU-starved host,
  not a defect that shows idle. No change was made to `history`; the next step stays the
  per-run index in the table below.

## Latency percentiles on 0.5.0

The section above is the record of 0.4.0 and is kept as measured. This one re-runs it on
v0.5.0, as the audit of 2026-12-29 asked (PRF-01), on the CI VM, for the write-ahead journal
and the compaction fix that came after the first measurement.

**Method.** The same command and parameters as the 0.4.0 runs: `python benchmarks/latency.py`
with its defaults (1 000 files, 30 passes, 50 invocations, ledger of 2 000 runs, journal of
50 000 undoable moves), two full runs one after the other, run under `nice -n 10` from a
fresh clone of tag `v0.5.0` (`64fb50c`), `PYTHONPATH=src:benchmarks`, 2026-12-29. Run 1 took
2 min 47 s, run 2 2 min 47 s. Conditions as the script recorded them: AMD EPYC 9V74 (16 vCPU),
64 GB RAM, Linux 7.0.0-1020-azure, Python 3.12.3, ext4. The VM was shared. Load average
(1, 5, 15 minutes) was 29.0 / 39.0 / 42.4 before run 1 and 33.4 / 37.1 / 41.2 after it, and
43.2 / 38.1 / 40.8 after run 2, on 16 CPUs: about 1.8 to 2.7 runnable tasks per CPU, against 1.8
to 2.2 per CPU for the 0.4.0 runs (21.0 to 26.9 on 12 CPUs).

What is not the same as for 0.4.0, so the two columns are not a controlled A/B of the code:
the machine (16 vCPU on a newer kernel and Python 3.12, against 12 vCPU, Linux 6.8 and Python
3.11), and `benchmarks/latency.py` itself, which since 0.4.0 repeats the first compaction
outside the timed commands (`restore_state`, commit `18de39c`), as on a machine that has run
cubby before. The percentiles are nearest-rank, and a p99 of the pass and command rows is
their slowest run (30 and 50 samples), as before.

**Results**, milliseconds unless marked. Before is 0.4.0, run 1 (the table above); after is
0.5.0, run 1, with the p95 of run 2 as the check against load:

| Path | n | p50 before | p50 after | p95 before | p95 after | p99 after | max after | p95 budget | Met | p95, run 2 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: |
| move | 29,970 | 0.50 | 0.13 | 5.19 | 0.20 | 19.09 | 142.55 | 10 | yes | 0.20 |
| pass, 1 000 files | 30 | 1.32 s | 475 | 2.32 s | 523 | 692 | 692 | 10 s | yes | 607 |
| idle pass | 30 | 0.84 | 1.05 | 4.48 | 1.56 | 2.85 | 2.85 | 100 | yes | 1.23 |
| `cubby --version` | 50 | 232 | 140 | 388 | 162 | 164 | 164 | 1 000 | yes | 165 |
| `cubby status` | 50 | 279 | 171 | 439 | 196 | 213 | 213 | 1 000 | yes | 188 |
| `cubby history` | 50 | 821 | 418 | 1 140 | 448 | 460 | 460 | 1 000 | yes | 467 |
| `cubby explain FILE` | 50 | 248 | 153 | 392 | 169 | 176 | 176 | 1 000 | yes | 171 |
| `cubby plan` | 50 | 410 | 245 | 604 | 268 | 271 | 271 | 2 000 | yes | 275 |
| `cubby run` | 50 | 3.62 s | 697 | 5.68 s | 844 | 869 | 869 | 5 s | yes | 790 |
| `cubby undo` | 50 | 1.74 s | 585 | 2.84 s | 644 | 711 | 711 | 5 s | yes | 658 |

**Budgets.** Every p95 budget is met, in both runs. The two that 0.4.0 missed are met by a
wide margin: `cubby history` (p95 448 and 467 ms against 1 000) and `cubby run` (844 and
790 ms against 5 000). No budget is missed, so there is no new miss to explain. What the
measurements do and do not say about why:

- **`cubby run`: measured.** `python benchmarks/run_journal_cost.py` (defaults) on this VM,
  same load: median 0.72 s with the journal as built, 0.69 s with it removed (0.4.0: 5.92 s
  and 4.37 s, so the journal added 1.55 s; now 0.03 s). One profiled run: journal compaction
  0.00 s (0.4.0: 1.99 s), the pass 1.06 s (0.4.0: 5.62 s). The fall is the compaction
  remembered across processes, plus a faster machine for the rest.
- **`cubby history` and the other interactive commands: the machine, not shown to be the
  code.** Every command that does not touch the journal fell too (`--version` 232 to 140 ms
  at the median), by 38 to 40%, and `history` fell by 49%, so most of its gain follows the
  interpreter and the CPU. This run cannot separate the two: no 0.4.0 `history` was run on
  this VM. The earlier idle-machine measurement of 0.4.0 (p95 0.27 to 0.30 s on 8 CPUs, see
  above) is the better comparison, and this 0.5.0 figure on a loaded host (p95 0.45 s) is
  higher than it, as a loaded host should give.
- **The write-ahead cost is not visible in this table.** The pass and the move have no
  0.4.0 run on this VM either, and the idle pass moved from 0.84 to 1.05 ms at the median in
  the opposite direction to the machine gain; the extra journal read for unfinished intents
  is a plausible cause, not a measured one. The cost of the
  fsync per group (0.15 to 0.18 s per 1 000-file pass) is in the section "Write-ahead
  journal" below, measured on one machine with the benchmarks of the two versions side by
  side. The pass of 475 ms here already contains that cost.
- **The tail of the move is the machine.** p95 0.20 ms, p99 19 ms and a slowest of 143 ms in
  run 1 (0.4.0 p99: 16 ms), on files that are all alike; run 2 tails are not tabled. The move has a p95 budget only.

Not verified: a 0.4.0 run on this VM (it would separate the code from the machine; it needs a
checkout of `v0.4.0` and the 0.4.0 benchmark script) and any run on an idle host.

## Write-ahead journal

Every move is now announced (an intent line) before it is made, in groups of up to 64 files or
1 s, with one fsync per group, so a crash between a rename and its journal line is recoverable.
A journal holds about twice as many lines per move. Before and after, same VM (16 cores, load
average 90 to 105 from other jobs, so read the ratios), benchmark suite at the merge base
against this branch, milliseconds:

| Measure | Before p50 | After p50 | After p95 |
|---|---|---|---|
| Sort pass, 1 000 files | 245 | 395 | n/a |
| `cubby run`, 1 000 files | 469 | 636 | 705 |
| `cubby undo` on a large journal | 530 | 590 | 627 |
| `cubby history` on a large journal | 420 | 416 | n/a |
| Idle pass | 0.4 | 1.1 | n/a |
| One move | 0.2 | 0.1 | n/a |

The cost is the fsync per group: 0.15 to 0.18 s per 1 000-file pass. Every figure stays within
the budgets above. Undo and the first run read the journal for unfinished intents; lines that
cannot hold one are skipped without parsing, which removed a 0.4 s regression found on the
first measurement. Memory: a pass holds up to 64 planned moves at a time.

## Moves across disks

A move across disks (the sorted folder and the destination on different filesystems) is now
copy, fsync, rename, fsync the folder, then delete the source, so a crash never leaves a
truncated file under a real name. The extra cost is deliberate: the bytes must reach the disk
before the original is deleted. A move on one disk is unchanged (p50 0.092 to 0.088 ms, p95
0.134 to 0.133 ms, base against branch on the same VM, which was loaded).

Method: tmpfs to ext4 on the CI VM, the merge base against this branch, median of 5 runs.

| Workload | Before | After |
|---|---|---|
| 300 files of 100 kB | 0.21 ms per file (64 ms) | about 10 ms per file (3.0 s) |
| 5 files of 50 MB | 29 ms per file | 165 to 174 ms per file |

The cost is the two fsyncs per file (the copy, then its folder) and the wait for the data to
reach the disk; it applies only to moves across disks.

## Compaction remembered across processes

`Journal.compact` now writes `journal.jsonl.compacted` (the journal's size and inode) after
every compaction attempt, and a new process reads it before deciding. A rewrite changes the
inode, so a hint for another file, or one larger than the file, is ignored; a missing or
damaged hint costs one compaction. Test:
`test_a_new_process_does_not_reread_a_journal_that_cannot_shrink`, which fails on the old
code (the journal is read three times in three new processes, not zero).

Before and after, same machine (AMD EPYC 9V74, 8 CPUs, load average 3 to 9 from other
work), same state (1 000 files, ledger of 2 000 runs, journal of 50 000 undoable moves,
10.4 MB), `benchmarks/run_journal_cost.py --rounds 10` and `benchmarks/latency.py`. The
benchmarks now repeat the first compaction outside the timed commands (`restore_state`),
as on a machine that has run cubby before; the before figures use the same benchmarks on the
old `src/`, where that step changes nothing:

| Measure | Before | After |
| --- | ---: | ---: |
| `cubby run`, median of 10 rounds (probe) | 0.53 s | 0.28 s |
| journal compaction, one profiled `run` | 0.75 s | 0.00 s |
| `cubby run`, p50 / p95 (50 runs) | 546 / 673 ms | 286 / 305 ms |
| `cubby history`, p50 / p95 | 256 / 303 ms | 249 / 265 ms |
| `cubby undo`, p50 / p95 | 333 / 392 ms | 324 / 352 ms |

`cubby run` on this machine was within its 5 s budget before; the gain is the 0.25 s a run
spent re-reading a journal it could not shrink, which grows with the journal (2 s at the
load of the original measurement). The figures of the sections above are the 2026-09-28
ones on a loaded 12-CPU machine and are left as measured.

## Limits and the next step

| Limit | Where it is reached | Effect | Next step if it matters |
|---|---|---|---|
| First sort of a very large folder | ~200 000 files: 2 to 3 min; 400 000 files: 10 min (337 s of CPU) on this loaded machine | the lock is held for the whole pass; a manual `cubby run` meanwhile waits, then stops with "another cubby process is sorting" | none needed: a one-off, and a stop request ends the pass between two files |
| Memory of the agent's pass | 135 bytes per file: 54 MB at 400 000 files (measured), about 135 MB at a million | none on any machine that runs a desktop | the listing itself: sort names in chunks on disk, only if folders of tens of millions of files appear |
| Memory of `cubby plan` and `cubby run` | 1.3 to 1.4 KB per file: `plan` 530 MB at 400 000 files, `run` 275 MB at 200 000 (measured) | a first manual sort of a very large folder on a small machine; the agent is not affected | print as it goes, in folder order rather than grouped (an output change), or group through a temporary file |
| Reading a large journal | 200 000 undoable moves: 1.3 to 1.6 s for `history` or `undo` (was 6 s) | interactive commands wait a second | a per-run index, so a command reads only the lines it needs |
| Journal size | 150 to 400 bytes per move in 0.4.0 (it records both paths); 0.5.0 also writes an intent per move, so about twice that: 595 bytes per move measured once on 1 000 files (journal size after one sorted pass; the measuring script is not in the repository) with paths of about 70 characters (intent and move lines together), never dropped while undoable | 60 to 160 MB after 200 000 moves nobody undid (twice the 0.4.0 figure, extrapolated, not measured; 0.4.0: 30 to 80 MB) | an age limit on undo, if users ask for one |

A Downloads folder with a few thousand files is two orders of magnitude below every limit.

## Single writer

Cubby is one process per user sorting one folder, serialized by a lock (see
`docs/architecture.md`, "One writer"). Nothing here scales out and nothing needs to: the
capacity questions are the ones in the table above.
