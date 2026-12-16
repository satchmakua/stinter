# Stinter

> Run a threaded Python program under Stinter and it names the shared objects whose
> reference counts the threads fight over, the lines that touch them, and what it is worth
> to fix each one, measured rather than guessed.

Free-threaded Python (3.14t, 3.15t) runs threads in parallel, but many threaded programs get
slower as threads are added. The usual hidden cause: every thread updates the reference count
of the same object, and the processor cores spend their time passing that one counter back and
forth. Profilers show the time inside interpreter functions; none of them says which object.

Stinter hooks the interpreter's shared reference-count path inside the running program, samples
1 call in 64, and reports each contended object by name:

```text
Finding 1 of 1: reference-count contention
  Object      functools.partial  functools.partial(<function f>, 1)
  Held by     the global SHARED in partial_toy.py, set at line 19
  Shared by   16 threads, two or more of them at once in 99% of 10 ms windows
  Touched at  partial_toy.py:30   fn(2)   16 threads   inside C: partial_vectorcall
  Fix         Give each thread its own: build functools.partial(f, 1) inside the thread.
```

`stinter try --immortal module:NAME` reruns the program at 1, 2, 4, 8 and 16 threads with that
object's counter switched off and prints both curves. On my machine (x86-64), for the shared
`functools.partial` in CPython issue 159157, that took 16 threads from 3.1 million to 290
million calls a second ([measured](https://github.com/satchmakua/stinter/blob/main/bench/results/README.md)).

It needs no root, no hardware counters and no special Python build, so it works in containers,
CI and WSL2. It runs on Linux x86-64 and aarch64, CPython 3.14t and 3.15t, installed from PyPI
into the free-threaded environment. Every speed figure in this README was measured on x86-64;
on aarch64 Stinter has only been run on a 2-CPU machine, where it names the same object but its
cost figures are lower and less steady (see Status).

**Status:** early, version 0.1.0, 2026-12-16. On Linux x86-64, `stinter run` runs a program under the sampler
and prints the report: on the reproducer for CPython issue 159157 it is one finding, the partial
bound to the global `SHARED`, with the line that calls it and `partial_vectorcall`, and on the
controls (the per-thread fix, a loop over each thread's own data, and CPython's own scaling
benchmarks) it finds nothing, on 3.14 and 3.15. `stinter try` measures what that finding is
worth, `stinter curve` how a program scales, and `stinter doctor` checks the interpreter.
[bench/results](https://github.com/satchmakua/stinter/blob/main/bench/results/README.md) has the benchmark, which one command (`bench/hunt.py`)
reruns and rewrites: R1 to R3, pydantic, msgspec, Jinja2 and every `ftscalingbench` benchmark on
3.14 and 3.15, with every finding priced by `try`. In Jinja2 it names MarkupSafe's `Markup`
class, which every escape takes a reference to through `super()`; making it immortal for the run
was worth 1.28x at 16 threads on 3.15.2 and 1.38x on 3.14.10. Each finding says what share of
the threads' CPU time went to dropping references to the object, at least, and what a drop cost
on average beside an uncontended one timed on the same machine at start; an object that is
shared but costs no more than that is not a finding. `stinter run --out FILE` saves the report
as JSON, `stinter report FILE` prints it again, and `--all` lists the objects that were shared
but not fought over. A finding is named by what holds it: a global, a class attribute
(`Config.CACHE`), another object's attribute (`SHARED.table`) or an item (`REGISTRY['main']`),
each with the line that binds it; by the call that handed it to a thread
(`threading.Thread(args=...)`, `ThreadPoolExecutor.submit`); and, with `--origins`, by the line
it was created at, from a second run with tracemalloc on that is not measured. On the
nearest-neighbour search from the forum (`bench/r3_nearest.py`, 10 million points) it names the
query point every thread reads, its three floats, and the line that hands it to the threads; its
fix for that, with a slice of the points per thread for the lock wait on the points (which
Stinter doesn't measure yet), took 8 threads from 0.83x of one thread to 4.88x (same machine,
CPython 3.15.2, 2026-12-05). aarch64 is built and tested on GitHub's arm64 runner (a 2-CPU
Neoverse-N2), where the issue 159157 reproducer gets the same finding, at least 7 to 9% of the
CPU time on those two CPUs (CPython 3.15.2, 2026-12-08); it has no numbers from a larger aarch64
machine yet, and on those two CPUs the finding sometimes falls just under the 1.5x cost bar
(1.44x and 1.45x in 2 of 9 runs). The four wheels (3.14t and 3.15t, x86-64 and aarch64,
`manylinux_2_28`) and the source distribution are built by the release workflow, each wheel
on its own processor, and each is installed with pip in a clean container and run before it
is published. Objects are named by matching the ones still alive when the program ends, so naming them
doesn't change how the program runs: the modern-di reproducer runs within 1% of its own speed
under Stinter. An object the program drops before it ends has no name unless `--pin` keeps it
alive, which can change the program's timing (that reproducer runs 50% faster with it), and the
report says when it was made that way. [ROADMAP.md](https://github.com/satchmakua/stinter/blob/main/ROADMAP.md) has the order.

---

## Install

Into a free-threaded Python 3.14 or 3.15 on Linux (WSL2 counts):

```bash
python3.15t -m pip install stinter
python3.15t -m stinter doctor
```

There are wheels for x86-64 and aarch64 with glibc 2.28 or newer. Anywhere else pip builds
from the source distribution, which needs [rustup](https://rustup.rs/). Installed this way,
each command below is `python -m stinter ...` in place of `uv run python -m stinter ...`.

## Run it from a checkout

Stinter builds on Linux, which includes WSL2. The steps below build it from the repository and
use the reproducers in `bench/`.

**Prerequisites:** [rustup](https://rustup.rs/) (check: `cargo --version`) and
[uv](https://docs.astral.sh/uv/) (check: `uv --version`). uv downloads free-threaded Python
3.15 on first use; `rust-toolchain.toml` names the Rust version and rustup fetches it.

1. In the repository folder, build the tap and install the tools:

   ```bash
   uv sync
   ```

2. Ask Stinter whether this interpreter can be profiled:

   ```bash
   uv run python -m stinter doctor
   ```

   It prints the interpreter, the platform, the address and first bytes of the two
   interpreter functions Stinter needs, and what the tap found when it worked the patch out
   without writing it, then ends with `Ready.` and exit status 0:

   ```text
   Stinter 0.0.1 doctor

     Interpreter  CPython 3.15.2, free-threaded, GIL off
     Platform     Linux x86_64
     Symbol       _Py_DecRefShared at 0x1801080
                  starts 48 8b 47 10 48 8d 48 fc 48 83 f8 02 0f 92 c2 0f 82 2b d6 38
     Symbol       _Py_SetImmortal at 0xdf5880
                  starts 48 8b 47 18 f6 80 b9 00 00 00 40 75 24 8b 47 0c 83 f8 ff 74
     Threads      1, which is what the patch needs
     Patch        48 8b 47 10 48 8d 48 fc at 0x1801080 would become e9 7b ff de ff cc cc cc,
                  a jump to a page at 0x15f1000. Worked out, not written.
     Code pages   may be changed here (tried on a copy of the function's page)
     Timer        2.40 GHz; the timing alone costs 23 ticks, an uncontended drop 23
     Inline drops 9 functions drop shared references without calling _Py_DecRefShared:
                  PyObject_ClearManagedDict, _Py_DecRefSharedIsDead, cleanup_worklist,
                  dict_dealloc, gc_collect_main, list_dealloc, method_dealloc,
                  subtype_dealloc, tuple_dealloc

   Ready. One blind spot: this build of the interpreter drops some shared references inline, in the functions named above, where the tap can't see them. An object dropped only there is missed, and one dropped there some of the time is counted low.
   ```

   The last lines are about the interpreter, not your program: the builds uv installs
   carry a copy of the function Stinter hooks inside a few others (mostly the ones that
   free a list, tuple or dict), and a reference dropped there isn't counted. That is one
   reason a report's figures say "at least". On CPython 3.15.2 it is under 1% of the shared
   drops in the reproducers here and a third to a half in the Jinja2 and pydantic
   benchmarks; on 3.14.10's x86-64 build it is half or more in most of them
   ([DESIGN.md](https://github.com/satchmakua/stinter/blob/main/DESIGN.md), section 9, has the counts).

   On an interpreter Stinter can't profile it says why, ends with `Not ready.` and exits 1:
   a GIL or debug build, a thread started before Stinter, a function it can't patch, or a
   system that forbids a program changing its own code. `stinter run --dry-run -- <command>`
   prints the same and stops there, without patching or starting the command.

3. Watch a program stop scaling. This runs the reproducer for CPython issue 159157 at 1, 2, 4, 8
   and 16 threads, five times each, and takes a little over a minute:

   ```bash
   uv run python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}
   ```

   The rate is in millions of calls a second, all threads together. It falls as threads are
   added:

   ```text
   threads          rate   speedup
         1         29.23     1.00x
         2         10.64     0.36x
         4          6.27     0.21x
         8          5.33     0.18x
        16          3.34     0.11x
   Each row is the median of 5 runs, after one warm-up run. Measured on Linux 6.18.58.1-microsoft-standard-WSL2, x86_64, 32 CPUs.
   ```

   Replace `shared` with `perthread` to run the control, where each thread has its own partial.
   On the same machine (Ryzen 9 8940HX, CPython 3.15.2, 2026-12-04) it rose from 39.14 to
   330.72, 8.45 times the one-thread rate.

4. Ask Stinter why. This runs the same reproducer once, at 16 threads for 2 seconds, with the
   sampler on:

   ```bash
   uv run python -m stinter run -- python bench/r1_partial.py shared 2 16
   ```

   The program's own output comes first, then the report (same machine, 2026-12-05):

   ```text
   calls/s=3.39M  r1_partial shared, 16 threads, 2 s, CPython 3.15.2, GIL off

   Stinter 0.0.1 · python 3.15.2 free-threaded · 17 threads · 2.2 s · 1 in 64 shared decrements sampled

   Finding 1 of 1: reference-count contention
     Object      functools.partial  functools.partial(<function f>, 1)
     Held by     the global SHARED in r1_partial.py, set at line 34
     Shared by   16 threads, two or more of them at once in 100% of 10 ms windows
     Cost        at least 38% of the threads' CPU time goes to dropping references to it
                 (1,463 ticks per drop on average; 23 when uncontended on this machine)
     Touched at  r1_partial.py:54   SHARED()   16 threads   100% of samples   inside C: partial_vectorcall
     Also hot    its .args (tuple (1,)), .func (function f), .keywords (dict {}): same lines

     Why   Threads that don't own them take and drop references to this object's fields at
           the line above, so all 16 threads write the same counters.
     Fix   Give each thread its own: create the functools.partial inside the thread
           function, or pass a fresh one to each thread.
     Or    Keep one, and hand each thread a ft_utils.local.LocalWrapper(SHARED).
     Note  The references are taken inside C (partial_vectorcall), not by your Python code.
           If that function is CPython's and a copy per thread isn't possible, this is
           worth reporting to CPython.
     Test  python -m stinter try --immortal r1_partial:SHARED -- python bench/r1_partial.py shared 2 {threads}

   Nothing else passed the thresholds. Samples dropped: 0. Thresholds: 200 samples, 2
   threads, 20% overlap, 1.5x uncontended cost, 1% of CPU time.
   ```

   "At least" is meant: the figure counts only the time inside the function that drops a
   reference, not the references being taken or the stalls in the caller. `--min-share 0.05`
   raises the bar from 1% of CPU time to 5%.

   The header counts 17 threads because the main thread is one. With `perthread` in place of
   `shared` the report is "No reference-count contention found." The command after `--` has to
   start the interpreter that runs Stinter: the program runs inside it, not in a second
   process.

5. Measure what the finding is worth. This is the report's Test line with `--rate` added,
   because the reproducer runs for a set time and prints its rate. It profiles the program
   once, then runs it at 1, 2, 4, 8 and 16 threads as it is and with `SHARED` and its three
   fields made immortal, so their reference counts are never written. It takes about three
   minutes:

   ```bash
   uv run python -m stinter try --immortal r1_partial:SHARED --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}
   ```

   ```text
   Immortal: SHARED and its .args, .func and .keywords, hot with it when profiled at 16 threads.

   threads        before  SHARED immortal      gain
         1         32.36            38.74     1.20x
         2         10.90            76.36     7.01x
         4          3.14           133.27    42.44x
         8          4.83           208.94    43.26x
        16          3.12           290.12    92.99x
   Rates as the program printed them; gain is immortal over before.
   Each row is the median of 5 runs, after one warm-up run. Measured on Linux 6.18.58.1-microsoft-standard-WSL2, x86_64, 32 CPUs.
   Experiment only: the object is never freed. The fixes listed in the report get the same effect safely.
   ```

   Immortal is the experiment, not the fix: it shows what is there to gain. The fix the report
   suggests, a partial per thread, is the program's `perthread` mode, and
   [bench/results](https://github.com/satchmakua/stinter/blob/main/bench/results/README.md) has both curves.

6. Keep a report. `--out` saves what the run found as JSON, and `report` prints it again
   from the file, word for word what the run printed:

   ```bash
   uv run python -m stinter run --out r2.json -- python bench/r2_modern_di.py shared 2 16
   ```

   ```bash
   uv run python -m stinter report r2.json --all
   ```

   This reproducer shares a good many objects that cost nothing to share. The report's last
   paragraph counts them ("17 shared but uncontended objects are listed with --all", same
   machine, 2026-12-05), and `--all` lists each one after the findings, with the thresholds it
   fell short of:

   ```text
   Shared but uncontended 1 of 17
     Object      modern_di.scope.Scope  <Scope.APP: 1>
     Held by     no module global
     Shared by   16 threads, two or more of them at once in 100% of 10 ms windows
     Cost        at least 0.9% of the threads' CPU time goes to dropping references to it
                 (136 ticks per drop on average; 23 when uncontended on this machine)
     Touched at  resolver_compiler.py:321   container.scope == scope   16 threads   100% of samples   bytecode: COMPARE_OP
     Short of    1% of CPU time
   ```

   `run` takes `--all` too. `report --json` prints the document itself: the format is
   `stinter.report/1`, it says where and when the run was measured, and later versions only
   add fields to it. Reading a file judges nothing again, so a finding stays a finding.

### Commands

| Command | What it does |
|---|---|
| `uv sync` | Build the tap and install everything |
| `uv run python -m stinter doctor` | Check the interpreter |
| `uv run python -m stinter curve -- <command with {threads}>` | Measure a program at 1, 2, 4, 8 and 16 threads |
| `uv run python -m stinter run -- python <program> <arguments>` | Run a program under the sampler and print the report |
| `uv run python -m stinter run --pin -- python <program> <arguments>` | The same, keeping every hot object alive so that one the program drops can be named; this can change the program's timing |
| `uv run python -m stinter run --out <file> -- python <program> <arguments>` | Run a program under the sampler, print the report and save it as JSON (`stinter.report/1`) |
| `uv run python -m stinter run --origins -- python <program> <arguments>` | The same, then the program once more with tracemalloc on, to say where each finding was created; the second run is not measured |
| `uv run python -m stinter report <file>` | Print a saved report again; `--all` also lists the objects that were shared but uncontended and the short-lived ones, `--json` prints the document |
| `uv run python -m stinter try --immortal <module>:<NAME> -- <command with {threads}>` | Measure a program with and without one object's reference count being written |
| `uv run python bench/r1_partial.py shared 2 8` | Run one reproducer once ([`bench/`](https://github.com/satchmakua/stinter/blob/main/bench/README.md)) |
| `uv run pytest` | Python tests |
| `cargo test` | Rust tests (no Python needed) |
| `uv run ruff check . && uv run ruff format --check .` | Lint and format check |
| `uv run pydoclint python bench && uv run mypy` | Docstring and type checks |
| `cargo fmt --all --check && cargo clippy --all-targets --all-features -- -D warnings` | Rust format and lint |
| `uv build --wheel` | Build the wheel |

To use Python 3.14 instead, put `UV_PYTHON=3.14t` in front of the `uv` commands.

### Notes

- **On WSL2 with the checkout on the Windows drive,** builds are much faster with the build
  output on the Linux side. Set these once per shell before `uv sync`:

  ```bash
  export CARGO_TARGET_DIR=~/.cache/stinter/target UV_PROJECT_ENVIRONMENT=~/.venvs/stinter
  ```

- **`cargo clippy --all-features` needs a Python to build against.** If it picks the wrong one,
  point it at the environment's: `PYO3_PYTHON=$(uv run which python)`.

- **The release wheels** come from [`.github/workflows/release.yml`](https://github.com/satchmakua/stinter/blob/main/.github/workflows/release.yml),
  started by hand (`gh workflow run release.yml`) or by a `v*` tag. It builds both
  interpreters' wheels in the `manylinux_2_28` image on an x86-64 and an arm64 runner,
  installs each with pip in a clean glibc 2.28 container with no network, runs `doctor` and
  the first reproducer there, builds and checks the source distribution, and keeps all five
  files as the run's artifacts. Started by hand it publishes nothing. Started by a tag such
  as `v0.1.0`, it then publishes the five files to PyPI through Trusted Publishing, once every
  check has passed and only if the tag matches the version they were built as (the
  `version` in `Cargo.toml`). `uv build --wheel` on your own machine makes a wheel for that
  machine's C library.

---

## How to report an issue

A good report includes:

- The whole output of `python -m stinter doctor`, pasted as text.
- What you ran and what happened, in plain language, with any error pasted verbatim.
- For a wrong or missing finding: the smallest program that shows it.

---

## Project docs

| Doc | What's in it |
|---|---|
| [DESIGN.md](https://github.com/satchmakua/stinter/blob/main/DESIGN.md) | The full design and rationale, the single source of truth. |
| [ROADMAP.md](https://github.com/satchmakua/stinter/blob/main/ROADMAP.md) | The milestone checklist: the plan and what's done. |
| [CONTRIBUTING.md](https://github.com/satchmakua/stinter/blob/main/CONTRIBUTING.md) | Conventions for commits and pull requests. |
| [`docs/`](https://github.com/satchmakua/stinter/tree/main/docs) | Longer notes and architecture decisions (ADRs). |

## Tech stack

Rust 1.96 for the tap (PyO3 0.30), Python 3.14+ with the standard library only for the command
line, built into one wheel by maturin 1.16. uv for environments, pytest and `cargo test` for
tests, Ruff, mypy, pydoclint and Clippy for lint.

## Licence

MIT, see [LICENSE](https://github.com/satchmakua/stinter/blob/main/LICENSE).
