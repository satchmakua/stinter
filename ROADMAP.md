# ROADMAP — Stinter

The milestone checklist. The reasoning behind each milestone is in
[DESIGN.md](DESIGN.md) §8; the numbers there (M0 to M9) are the numbers here.

**Rules of the road:**
- Each milestone is an **independently runnable** slice: something testable end to end, not
  an internal-only refactor.
- Every milestone ends with explicit **Test** steps: what to do and what should happen. These
  are the acceptance criteria.
- Each milestone ends in a **number**, published with where it was measured.
- Counts and scopes are budgets, not promises: a milestone that grows gets split.
- Check a box **only after its Test passes**.

Commands below assume a Linux or WSL2 shell in the repository, after `uv sync`. `stinter` is
short for `uv run python -m stinter`.

---

## Phase 0 — Walking skeleton

- [x] **Skeleton and it runs.** One wheel from a Rust tap and a Python command line; `stinter
  doctor` finds `_Py_DecRefShared` and `_Py_SetImmortal` through the tap and reads their first
  bytes; lint, types, docs and tests wired up, locally and in CI.
  **Test:** `uv sync`, then `uv run python -m stinter doctor` ends with `Ready.` and exit status 0
  on 3.15t and on 3.14t (`UV_PYTHON=3.14t`); `uv run pytest` and `cargo test` are green.
  Passed 2026-12-04 on WSL2 (CPython 3.15.2 and 3.14.10, x86-64).

## Phase 1 — The first result

**M0: R1 and R2, end to end** (DESIGN.md §8). Seven steps; each runs on its own.

- [x] **M0.0 — Look again before building.** Search the CPython tracker and
  discuss.python.org for a reference-count contention detector shipped or proposed since
  2026-12-02 (DESIGN.md §9, first risk).
  **Test:** DESIGN.md §1.3 and §9 state what was found and the date; if CPython now has a
  detector, §9 says how Stinter's scope changes before any code is written.
  Passed 2026-12-04: nothing shipped or proposed; scope unchanged.

- [x] **M0.1 — The reproducers.** R1 (one shared `functools.partial`, CPython issue 159157)
  and R2 (modern-di resolving one singleton, issue 435, pinned to the release current on
  2026-08-30) in `bench/`, each taking a thread count and printing a rate.
  **Test:** `uv run python bench/r1_partial.py shared 2 8` prints a `calls/s=` line; so does the
  per-thread control (`perthread`) and R2.
  Passed 2026-12-04 on WSL2 (CPython 3.15.2 and 3.14.10). R2's control is `isolated`, the
  "fully thread-local" row of the issue's own table.

- [x] **M0.2 — `stinter curve`.** Runs a command at 1, 2, 4, 8 and 16 threads, median of 5 runs
  after a warm-up, with `{threads}` substitution and `--rate REGEX` (DESIGN.md §6.1).
  **Test:** `stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}`
  prints five rows; R1 falls as threads are added and the per-thread control rises.
  Passed 2026-12-04 on WSL2 (CPython 3.15.2, Ryzen 9 8940HX): R1 went from 29.23M calls a
  second at 1 thread to 3.34M at 16 (0.11x); the per-thread control from 39.14M to 330.72M
  (8.45x). R2 went from 3.88M to 1.16M (0.30x); its control from 6.25M to 58.46M (9.35x).

- [x] **M0.3 — The tap.** Patch `_Py_DecRefShared` on Linux x86-64 (decode and relocate the
  displaced instructions with iced-x86, write the jump), the countdown fast path, sampling 1 in
  64 with object, type, thread, frame and caller, a ring buffer per thread, and the collector's
  per-object tables (DESIGN.md §4.2, §6.6, §6.7).
  **Test:** `cargo test` relocates the real entry bytes of 3.14.10 and 3.15.2 and the trampoline
  behaves like the original; R1 at 8 threads under the tap reports samples for the partial's
  function, arguments and keywords (the three objects each call takes and drops), with zero
  dropped; the patched program's output is unchanged.
  Passed 2026-12-04 on WSL2 (CPython 3.15.2, Ryzen 9 8940HX): in 1 second at 8 threads the tap
  took 211,207 samples and dropped none; the three most sampled addresses were the partial's
  function, arguments and keywords (about 70,400 samples each, all 8 threads, two or more
  threads in 119 of 119 windows), and nothing else passed 50. On 3.14.10, whose x86-64
  build drops the partial inline, out of the tap's sight (DESIGN.md §9), the
  same run took 20 samples; R2 is sampled on both versions.

- [x] **M0.4 — Pinning and resolution.** The hot list and pinning, then at exit: type, holder
  (module global), the lines that touch the object, the C caller (DESIGN.md §4.4).
  **Test:** on R1 the resolver returns `functools.partial`, the global `SHARED`, the worker
  loop's call line and `partial_vectorcall`, without touching any pointer it doesn't hold a
  reference to.
  Passed 2026-12-04 on WSL2 (CPython 3.15.2): after 1 second of R1 at 8 threads the tap had
  pinned 3 objects, and the resolver returned `functools.partial(<function f>, 1)`, held by
  the global `SHARED` set at `r1_partial.py` line 34, its `.func`, `.args` and `.keywords`
  listed under it, touched at line 54 (`SHARED()`, 8 threads, every sample) inside
  `partial_vectorcall`. Resolving took 0.12 seconds. On R2 it names the container bound to
  `CONTAINER`, the singleton under its cache entry, and `Scope.APP`, on 3.14.10 too.

- [x] **M0.5 — `stinter run` and the text report.** The report in DESIGN.md §6.2's wording,
  including the "nothing found" wording.
  **Test:** `stinter run -- python bench/r1_partial.py shared 2 16` prints `Finding 1 of 1` naming
  the partial bound to `SHARED`, with the worker loop's line and `partial_vectorcall`; on R2 the
  report names the singleton, listed under the cache entry that holds it, and the container
  bound to `CONTAINER`; the per-thread control prints no finding.
  Passed 2026-12-04 on WSL2 (CPython 3.15.2, Ryzen 9 8940HX, 16 threads, 2 seconds). R1: one
  finding, `functools.partial(<function f>, 1)` held by the global `SHARED` set at
  `r1_partial.py` line 34, 16 threads, two or more at once in 100% of windows, 648 ticks a drop,
  touched at line 54 (`SHARED()`, every sample) inside `partial_vectorcall`, its `.args`,
  `.func` and `.keywords` listed under it, no samples dropped. The per-thread control: "No
  reference-count contention found". R2: 15 findings, among them modern-di's `CacheItem`
  with `its .cache (__main__.Service object)` under it, and the container bound to
  `CONTAINER`. On my machine the cache entry came first and the container second in 6 runs of
  6; on the 4-core CI runner the container came first. The Test first said "the first finding is the singleton": the
  singleton and the cache entry that holds it are both hot, and DESIGN.md §4.3 lists the one
  under the other; and 13 of the 15 findings sit at 24 ticks a drop, the counter's floor,
  shared but not fought over. Ranking and thinning them needs the calibrated cost, so that
  part of the Test moved to M1. On 3.14.10 R1 has no finding (its drops are inline there, DESIGN.md §9)
  and R2 has 10,
  the singleton third.

- [x] **M0.6 — `stinter try --immortal`, and the real fix.** The immortal experiment
  (DESIGN.md §6.5), then the per-thread fix applied to R1 and both curves published in
  `bench/results/`.
  **Test:** `stinter try --immortal r1_partial:SHARED --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}`
  prints before and after curves with a gain column. **Number:** R1 at 16 threads before and
  after (0.11x and about 8.5x on my machine on 2026-12-04), and Stinter's overhead at 16 threads, at most 10%.
  Passed 2026-12-04 on WSL2 (CPython 3.15.2, Ryzen 9 8940HX; the processor load at each
  measurement is in [bench/results](bench/results/README.md)). `try` printed both curves: at
  16 threads 3.12M calls a second as it is and 290.12M with `SHARED` and its three fields
  immortal, 92.99x (60.95x and 68.09x in two runs on a busier machine). R1 at 16 threads ran
  at 0.10x its one-thread rate before the fix and 7.72x after. Under the sampler R1 ran 2%
  faster on average over four pairs (between 2% slower and 6% faster), so no cost that can be
  told from noise. The Test first had no `--rate`: R1 runs for a set time, so without it both
  columns are the same wall time; `try` now says so. One thing found on the way goes to M1:
  R2 runs about two thirds *faster* under the sampler, because of the pin (DESIGN.md §9).

## Phase 2 — A tool worth trusting

**M1: Contention, not sharing** (DESIGN.md §8). Four steps; each runs on its own. The 10 ms
windows and the drop count were built with the tap in M0.3.

- [x] **M1.1 — Calibration and the cost figure.** The tap times its uncontended decrements at
  start; the cost-ratio and CPU-share thresholds join the three that were applied; the report's
  Cost line gets its share of CPU time and the uncontended figure (DESIGN.md §4.3, §6.2);
  `stinter run --min-share`.
  **Test:** `stinter run -- python bench/r1_partial.py shared 2 16` prints one finding whose Cost
  line reads "at least N% of the threads' CPU time goes to dropping references to it (N ticks
  per drop; N when uncontended on this machine)"; the per-thread control prints no finding; on
  R2 the objects at the uncontended cost are no longer findings.
  Passed 2026-12-04 on WSL2 (CPython 3.15.2, Ryzen 9 8940HX, 16 threads, 2 seconds, processor
  load 12 to 18%). R1: one finding, at least 40% of the threads' CPU time, 864 ticks per drop
  against 23 uncontended. The per-thread control: no finding. R2: 10 findings where M0.5 had
  15, the cache entry that holds the singleton first (at least 8%, 288 ticks per drop against
  24), then the container (4%, 120 ticks), and 6 shared objects no longer findings. That R2
  report is of the program as the pin changes it (DESIGN.md §9). With `--no-pin`, measured the
  same day at 9% load, every R2 object's median drop is 24 ticks, the uncontended figure, and
  the sampled objects add up to 9% of the CPU time against 31% with the pin: R2 as it really
  runs spends its time waiting for locks, and at most one object reaches the thresholds. M1.3
  and M1.4 settle what the report should say about it. On 3.14.10 R1 has no
  finding (its drops are inline there, DESIGN.md §9), and R2 has one at the edge of the thresholds or none.

- [x] **M1.2 — The JSON report.** `stinter run --out FILE` writes `stinter.report/1`;
  `stinter report FILE [--all] [--json]` prints it again, with the uncontended and short-lived
  objects under `--all` (DESIGN.md §6.1, §6.2).
  **Test:** `stinter run --out r1.json -- python bench/r1_partial.py shared 2 16`, then
  `stinter report r1.json` prints the same report the run did, and `--all` lists the objects the
  closing counted.
  Passed 2026-12-04 on WSL2 (CPython 3.15.2, Ryzen 9 8940HX, 16 threads, 2 seconds, processor
  load 17 to 25% before the runs and 48% after). R1: `report r1.json` printed the run's report
  to the character, one finding (at least 37% of the threads' CPU time, 1,128 ticks per drop
  against 23); its closing counts nothing else, and `--all` adds nothing. R2, where there is
  something to count: the closing says "18 shared but uncontended objects are listed with
  --all", `report r2.json --all` lists 18, each with the thresholds it fell short of, and
  ends "are listed above". A program that drops its hot objects before it ends, run with
  `--no-pin`: `--all` lists its 4 short-lived objects by type and line. On 3.14.10 the saved
  reports print the same as their runs too (R1 no finding; R2 no finding and 13 objects
  under `--all`). Two things differ from the first design: nothing is written unless `--out`
  names a file, and `run` takes `--all` as well, so the closing's "listed with --all" holds
  with or without a file.

- [x] **M1.3 — The controls, and the thresholds set from them.** The pure-computation loop and
  the `ftscalingbench` benchmarks that scale join R1's per-thread control in
  `bench/`; the five thresholds, and which figure the cost test reads, are set from what R1,
  its per-thread control and those controls measure. R2 is not something the thresholds have
  to catch: at its own speed it waits for locks and is M7's reproducer (DESIGN.md §9), and
  until M7 "No reference-count contention found ... look at lock waits" is the right report
  for it. Two things the first runs showed belong here: R1
  at 2 threads runs at a third of its one-thread rate with a median drop at the uncontended
  cost, so the median misses it; and a drop that is preempted is timed by the wall clock, so
  with more threads than processors "at least" may read high, which is not measured yet.
  **Test:** zero findings on every control (R1 per-thread, the pure-computation loop, the
  `ftscalingbench` benchmarks that scale, and a refusal on the GIL build).
  **Number:** false findings on all controls (target 0).
  **Done 2026-12-05.** 0 false findings in 18 control runs: R1 `perthread`,
  `bench/local_compute.py` and the `ftscalingbench` benchmarks that scale, 3 runs each at 16
  threads on each of CPython 3.15.2 and 3.14.10 (WSL2, Ryzen 9 8940HX; Windows processor load
  47% then 30% around the 3.15.2 runs, 29% then 4% around the 3.14.10 runs). With the GIL on,
  `run` refuses in the design's words and exits 1. R1 shared is one finding in 12 of 12 runs at
  2, 4, 8 and 16 threads on 3.15.2 (at least 19% of the CPU time at 2 threads, 37 to 38% at 16). The
  cost test now reads the mean drop, with a bar of 1.5x; a sample longer than 50 µs counts as a
  call but not as time, so a preemption can't push a share over 100%. Which `ftscalingbench`
  benchmarks scale depends on the interpreter (3.15.2: all but `deepcopy`; 3.14.10: also not
  `descriptor`, `enum_attr` and the two namedtuple ones), and the rest are findings. 8x, the
  bar first planned, is above what this machine gives anything, so the controls are those
  that scale 6x or more. The controls also found two places where Stinter ran a program
  differently from `python`, both fixed: its code constants were left mortal, and its
  `__builtins__` was a dict (DESIGN.md §4.3, §5).

- [x] **M1.4 — Naming without changing the program.** Keeping every hot object alive made R2
  about 65% faster (DESIGN.md §9). Now objects are named by matching the ones still alive
  when the program ends; the tap pins only an object a pin can't change the reading of;
  `--pin` pins every hot object and the report says so; `--no-pin` takes no reference at all
  (DESIGN.md §4.4).
  **Test:** R2 runs at the same rate on its own, under `stinter run`, and with `--no-pin`.
  R1's report names `SHARED` and its three fields in all three modes. A program that drops
  its hot objects before it ends gets "No finding has a name" with `--no-pin` and the object's
  name with `--pin`.
  **Number:** overhead at 16 threads on R1 and R2 (target under 5% in either direction; R3
  joins when M2 adds it).
  Passed 2026-12-04 on WSL2 (CPython 3.15.2, Ryzen 9 8940HX, 16 threads, 2 seconds, median of
  5 interleaved runs, processor load 11 to 28%), in millions of calls a second. R1: 3.23 on
  its own, 3.29 under Stinter (+1.9%), 3.33 with `--no-pin` (+3.1%), 3.27 with `--pin`
  (+1.2%). R2: 1.17 on its own, 1.18 under Stinter (+0.9%), 1.13 with `--no-pin` (-3.4%),
  1.75 with `--pin` (+50%). R1's finding reads the same in every mode. The first version of
  this Test also asked for R2's report to name the singleton, and that clause is gone: at its
  own speed a drop on R2 costs one or two steps of the counter (47 or 48 ticks against 23),
  and from run to run the report has no finding, or one or two at the edge of the thresholds
  (the container, at least 1.4%). The singleton was the first finding only in the program the
  pin made. What R2 is a test of was settled the same day: lock waits, as M7's reproducer.

- [x] **M2 — Names and origins.** Holders through module globals and attributes, binding lines
  from `co_positions()`, thread hand-offs, `--origins`, related-object grouping, the fix
  catalogue (DESIGN.md §4.4, §6.3, §6.4). Split in four, done in order:

- [x] **M2.1 — Hand-offs and R3.** `bench/r3_nearest.py`; the calls that hand objects to threads
  recorded while the program runs (DESIGN.md §6.3); a list, tuple or dict named for its items
  when a global holds it or a thread was handed it; "Handed to" in the report and `handed` in
  the saved one; the fix for a container fought over through its items; `try` reaching items.
  **Test:** on R3 (nearest neighbour over 10 million points) the report names `query_point`,
  its three floats as its items, the line that binds it and the line that hands it to threads.
  `points` is a lock wait, not a reference count: it is M7's, like R2 (DESIGN.md §9).
  **Number:** the suggested fix, applied with the slice per thread that `points` needs, scales
  R3 to at least 4x at 8 threads.
  **Done 2026-12-05.** On CPython 3.15.2 and 3.14.10 (WSL2, Ryzen 9 8940HX), every run at 8
  threads names `query_point` ("Held by the global query_point in r3_nearest.py, set at line
  219"; "Handed to threads at r3_nearest.py:184 as query_point"), its three floats as `[0]`,
  `[1]`, `[2]`, and the fix `array.array('d', query_point)`. Its share sits at the 1% bar
  (0.6 to 1.8% of the CPU time), so some runs list it under `--all` rather than as a finding:
  the reads' cost is in cache-line traffic the timed drop doesn't see. The fix with a slice of
  the points per thread (`own-all`) takes 8 threads from 3.92 to 19.14 million distance checks
  a second, **4.88x** (median of 5, 3.15.2, Windows processor load 35% before and 51% after);
  as written, 8 threads run at 0.83x of one. Under Stinter R3 runs at its own speed (16
  threads, 5 interleaved runs: median 1.56M alone, 1.59M under Stinter).

- [x] **M2.2 — Holders through attributes.** A finding held by a class attribute, or by the
  attribute of another hot object, names it ("the class attribute `Config.CACHE`",
  "`SHARED.args`") with the line that binds it.
  **Test:** a program whose threads share a class attribute's object, and one whose threads
  share an object through another's attribute, each get the holder named with its line.
  **Done 2026-12-05.** "Held by the class attribute Config.CACHE in program.py, set at line 5"
  and "Held by the attribute SHARED.table in program.py (SHARED is set at line 9)", on CPython
  3.15.2 and 3.14.10 (WSL2, Ryzen 9 8940HX), from two four-thread programs in
  `tests/test_run.py`. A shared object one item deep in a global container is named the same
  way ("the item REGISTRY['main']"). On 3.14.10 a copy from one local to another
  (`held = cache`) reaches no decrement the tap hooks, so the programs share the object through
  a bound method of it (`held = cache.get`), which both interpreters count.

- [x] **M2.3 — `--origins`.** A second run with `tracemalloc` on from startup, matched to the
  first run's findings by type and holder, for the line each object was created at
  (DESIGN.md §4.4).
  **Test:** a program whose hot object is built in a function and kept in a module-level dict
  gets "created at" with that function's line, and the first run's numbers are untouched.
  **Done 2026-12-05.** `REGISTRY["main"] = build()` gets "Created at  program.py:7", the line
  in `build` that makes the dict, on CPython 3.15.2 and 3.14.10 (WSL2); without `--origins`
  the line reads "not recorded; rerun with --origins". The findings are judged once, from the
  measured run; the second run only fills in `created`, and a table test checks that no
  number or verdict changes. A finding whose global or class attribute already gives its
  line gets no second run at all: on R3, whose 10 million points made tracemalloc's records
  outgrow WSL2's 7 GB, `--origins` now runs nothing extra.

- [x] **M2.4 — The rest of the fix catalogue.** `sys.intern()` for strings built at run time, the
  C-extension rows (immortal at creation, deferred reference counting), and functions,
  classes, modules and code objects (DESIGN.md §6.4).
  **Test:** each row's situation as a table test, offered where it applies and nowhere else;
  no advice ever says to make an object immortal from Python.
  **Done 2026-12-05.** `tests/test_fixes.py` gives each row its situation (a string built at
  run time, an object made by a compiled extension and collected or not, a class, a function,
  a module, a code object, a container fought over through its items) and checks the row is
  offered there and nowhere else; every piece of advice is checked for "sys." immortality,
  and the only "immortal" it may say is `PyUnstable_SetImmortal` in an extension's own C.

- [ ] **M3 — The benchmark and the hunt.** R4 over all of `ftscalingbench`; the pydantic-core,
  msgspec and Jinja2 benchmarks; curves as SVG; a results page in the repository; issues or pull
  requests upstream where Stinter finds something.
  **Test:** one command reruns the whole benchmark and rewrites the results page.
  **Number:** findings per library, each with its immortal-experiment gain; at least one
  upstream pull request. Split in four, done in order:

- [x] **M3.1 — The libraries' benchmarks.** `bench/lib_pydantic.py`, `bench/lib_msgspec.py` and
  `bench/lib_jinja2.py` (DESIGN.md §7.1), each with a `shared` mode (one long-lived object every
  thread uses, as a web server would) and a `perthread` mode (one per thread), on the
  `calls/s=` harness; the libraries pinned in the `bench` dependency group.
  **Test:** each runs on 3.14t and 3.15t with the GIL off; `stinter run` on each `shared` mode
  at 16 threads prints a report, and its findings are written down with their `try` gains.

- [x] **M3.2 — R4.** `bench/r4_ftscaling.py` runs one `ftscalingbench` benchmark per mode on the
  same harness, so `curve`, `run` and `try` read it like the other programs; R4 is the
  benchmarks that don't scale on the interpreter at hand.
  **Test:** `stinter run` on each of R4's benchmarks at 16 threads; every finding is checked by
  `try --immortal` and counts as false unless it raises throughput by at least 10%
  (DESIGN.md §7.2).

- [x] **M3.3 — One command for the whole benchmark.** `bench/hunt.py` runs every program's
  curves, `stinter run` and `try` on each finding, draws the curves as SVG (matplotlib, in the
  `bench` group) and rewrites `bench/results/README.md` from what it measured.
  **Test:** one command reruns the whole benchmark and rewrites the results page.

- [ ] **M3.4 — Upstream.** For each finding worth reporting, an issue or pull request to its
  project, with the before and after curves.
  **Number:** findings per library, each with its immortal-experiment gain; at least one
  upstream pull request.

## Phase 3 — Release

- [ ] **M4 — aarch64 and the first release.** The aarch64 patcher, CI on `ubuntu-24.04-arm`,
  wheels for 3.14t and 3.15t on both architectures, the full `doctor` (patchability, counters,
  `--dry-run`), `stinter 0.1` on PyPI through Trusted Publishing.
  **Test:** `python3.15t -m pip install stinter` in a clean container, then `stinter run` on R1
  names `SHARED`. **Number:** R1 to R3 findings identical on x86-64 and aarch64. Split in six,
  done in order:

- [x] **M4.1 — The aarch64 relocator.** `rust/tap/src/patch/aarch64.rs`, pure like the x86-64
  one: which instruction a jump at the entry displaces, its copy for a trampoline, the jump and
  the gate (DESIGN.md §4.2). It compiles and tests on any processor.
  **Test:** `cargo test` on x86-64: the real `_Py_DecRefShared` of the aarch64 builds of 3.14.10
  and 3.15.2 (fixtures) relocates; every kind of instruction that names an address keeps it;
  what can't move is refused.

- [x] **M4.2 — The aarch64 hook and installer.** The assembly fast path and sampled path, the
  timer, the nearby page and the write with the instruction cache flushed; `calibrate` and `tap`
  built for both processors.
  **Test:** the gate passes on an aarch64 build of both interpreters under `qemu-aarch64`, and
  `stinter run` on R1 names `SHARED` there.
  Passed 2026-12-08 under `qemu-aarch64` 10.2.1 in WSL2, CPython 3.15.2 and 3.14.10: clippy
  for the target, the Rust tests (65), pytest (3.15.2: 449 passed; 3.14.10: 443 passed, 6
  skipped) and `doctor`; on 3.15.2 R1 at 8 threads is one finding, the global `SHARED`. Three
  things an emulator can't give, left for M4.3: the test that draws the charts (no arm64 zlib
  beside the emulator), any timing, and the single-thread check as shipped (qemu keeps a thread
  of its own in the process, so the test build leaves one out).

- [x] **M4.3 — CI on `ubuntu-24.04-arm`, and the aarch64 numbers.** The gate on real aarch64
  hardware for 3.14t and 3.15t.
  **Number:** R1 to R3 findings identical on x86-64 and aarch64, and what the sampler costs at
  1 in 64 there (DESIGN.md §9's open question).

  Passed 2026-12-08: the gate is green on GitHub's `ubuntu-24.04-arm` runner (Neoverse-N2,
  2 CPUs) for CPython 3.15.2 and 3.14.10, in three CI runs. The numbers, all from 2-CPU
  runners, and not all the ones hoped for:
  - **Findings.** R1 on 3.15.2 is one finding, `SHARED`, on both processors in every run
    (aarch64: 1.7x to 2.5x the uncontended drop at 2, 4 and 8 threads, at least 7 to 9% of the
    CPU time), and both controls are clean on both. R1 on 3.14.10 is a finding on aarch64 (5
    of 6 runs) and not on x86-64, where that build drops the reference inline (DESIGN.md §9).
    R2 and R3 are never findings on the aarch64 runner; on the x86-64 runners their objects
    sit on the 1.5x bar and are findings or not by the processor the job was given. So
    "identical" holds for R1 on 3.15 and the controls, and is not shown for R2 and R3: R3's
    finding needs more than two threads running at once, and no aarch64 machine with more
    cores was at hand.
  - **The baseline.** The counter runs at 1 GHz; the timing alone is 13.3 to 13.5 ticks and
    the uncontended drop 13.4 to 14.0. The 1.5x bar stays (DESIGN.md §4.3).
  - **The sampler's cost at 1 in 64.** R2 at 8 threads on the runner's 2 CPUs: -8.8%, +3.0%,
    -6.7%, +3.4% over four jobs, against -5.1% to -11.4% on x86-64 runners of the same size.
    A laptop held to 2 CPUs loses 10% too, so that is the machine's size and not the
    processor. G3's 16-thread figure on aarch64 is still open (DESIGN.md §9).
  - **Not shown:** a guarded page staying guarded. The runner's processor has no branch
    target identification, so that test has nothing to check there.

- [x] **M4.4 — The full `doctor`.** Patchability (the patch worked out and not written,
  `--dry-run`), threads already running, the timer, whether code pages may be changed, and the
  scan for copies of the decrement outside the hooked function (DESIGN.md §6.7, §9).
  **Test:** `stinter doctor` ends `Ready.` on both interpreters and both processors, and names
  the reason in plain words on an interpreter built to be refused.
  Passed 2026-12-08, CPython 3.15.2 and 3.14.10: `doctor` ends `Ready.` on x86-64 (WSL2 and
  GitHub's runners) and on aarch64 (under `qemu-aarch64`, and on GitHub's arm64 runner), in
  about 0.2 s on x86-64 with the 47,000 functions of the interpreter's file read. On every
  one of the four builds it ends `Ready. One blind spot`: 9 to 17 functions carry a copy of
  the decrement the tap can't see (DESIGN.md §9), which is a limit of every report so far
  and not a refusal. Refused in plain words, each on a real process: a GIL build (the
  system's CPython 3.14.4), a thread started before Stinter, and a process under the
  kernel's `PR_SET_MDWE`, where `run` leaves the interpreter unpatched and the program still
  runs. The debug-build refusal is pinned by a table test only; no debug build was at hand.

- [x] **M4.5 — Wheels.** `cp314-cp314t` and `cp315-cp315t`, `manylinux_2_28`, x86_64 and
  aarch64, built by a release workflow.
  **Test:** each wheel installs in a clean container with `pip` and `stinter run` on R1 names
  `SHARED`.
  Passed 2026-12-08, with one wheel that can't name it and two that name it without always
  calling it a finding. `.github/workflows/release.yml` builds the four wheels inside the
  `manylinux_2_28` image, two on an x86-64 runner (Xeon 6975P-C, 2 CPUs) and two on an arm64
  one (Neoverse-N2, 2 CPUs), nothing cross-compiled and nothing emulated. Each native module
  asks for no glibc symbol newer than 2.28, and no wheel has a dependency. Each was installed
  with `pip install --no-index` into a fresh venv in an AlmaLinux 8.10 container (glibc 2.28,
  no compiler, no network) holding uv's CPython 3.14.10 or 3.15.2, and `stinter doctor` ends
  `Ready.` there on all four. Then `stinter run` on R1, nine runs a wheel over two runs of
  the workflow (six at 8 threads, three at 2):
  - **3.15, x86-64:** `SHARED` is the one finding in 9 of 9 (1.73x to 2.05x the uncontended
    drop, at least 67 to 77% of the CPU time). The same file on a 32-CPU laptop under WSL2:
    3 of 3, at least 32 to 35%.
  - **3.15, aarch64:** the finding in 7 of 9 (1.5x to 2.5x, at least 5.5 to 8.4%). The other
    two, both at 8 threads, read 1.44x and 1.45x against the 1.5x bar and list `SHARED` as
    shared but uncontended.
  - **3.14, aarch64:** the finding in 5 of 9 (2.4x to 3.2x, at least 8.5 to 13.7%). The
    other four read 1.04x to 1.13x and list it as shared but uncontended. That build runs
    R1 at one of two costs on this runner, at 2 threads as at 8, and I don't know why yet.
  - **3.14, x86-64:** no finding and no sample of `SHARED`, 9 of 9. That build drops the
    reference inline, where the tap can't see it (DESIGN.md §9). What was shown there: the
    wheel installs, `doctor` ends `Ready.`, the program runs under the sampler, and the
    report is "No reference-count contention found".

  So on the three builds that can see it, all 27 reports name `SHARED`, the line that binds
  it, the line that calls it and its threads; whether its drop clears the cost bar on two
  CPUs is the runner's to say, as in M4.3. The workflow fails a wheel that doesn't install,
  that `doctor` refuses, or whose tap never sees `SHARED`; it prints the rest. The
  `emulated` test feature is in no wheel: run under `qemu-aarch64`, both aarch64 wheels
  refuse to patch because of the emulator's second thread, as a shipped build must. The
  wheels are workflow artifacts, version 0.0.1; nothing is published.

- [x] **M4.6 — `stinter 0.1` on PyPI** through Trusted Publishing.
  **Test:** `python3.15t -m pip install stinter` in a clean environment, then `stinter run`
  on R1 names `SHARED`.
  Done: 0.1.0 published 2026-12-24 ([pypi.org/project/stinter](https://pypi.org/project/stinter/)),
  four wheels and the source distribution. A `v*` tag runs the `publish` job in
  `.github/workflows/release.yml` once the files pass their checks, and only if the tag
  names the version they were built as. Checked 2026-12-27 in a new virtual environment
  with nothing else in it (CPython 3.15.2, WSL2): R1 at 16 threads names `SHARED`, at least
  24% of the CPU time, with other programs using nearly all of the machine.

- [ ] **M5 — Hardware ground truth.** `stinter verify` with `perf c2c` and the heap map, on this
  laptop booted into Linux from a USB drive (DESIGN.md §4.5).
  **Test:** `stinter verify -- python bench/r1_partial.py shared 2 16` prints the hardware's top
  10 contended objects beside Stinter's findings. **Number:** agreement on each reproducer
  (target 9 of 10), and bare-metal curves beside the WSL2 ones.

- [ ] **M6 — 3.16.** Pass the benchmark on 3.16's first beta (2027-05-04); 3.16 alphas in CI
  from 3.16.0a3.
  **Test:** the CI matrix has a 3.16 row and it is green. **Number:** the benchmark's results on
  3.14, 3.15 and 3.16 side by side.

## After v1, in order

- [ ] **M6.5 — Count the inline drops.** Patch each copy of the decrement's loop that `doctor`
  finds inside another function (DESIGN.md §9), and refuse any copy that can't be patched
  safely, so a report on 3.14 sees what one on 3.15 does.
  **Test:** on uv's x86-64 build of 3.14.10, `stinter run` on R1 names `SHARED`. **Number:** the
  share of shared drops still unseen in each program of DESIGN.md §9's table, before and after.
- [ ] **M7 — Lock contention** on objects' own mutexes (hook `_PyCriticalSection_BeginSlow`
  and `_PyMutex_LockTimed`). Its reproducer is R2 (`bench/r2_modern_di.py shared`): at its own
  speed its threads wait on the locks that failed lock-free slot reads fall back to
  (DESIGN.md §9).
- [ ] **M8 — Native Windows x86-64.**
- [ ] **M9 — Attaching to a running process** with eBPF.

---

**North star:** a library maintainer runs Stinter on a program that doesn't scale, and the first
finding is the object an expert would have named, with a measured number for the fix.
