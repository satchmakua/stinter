# bench

The programs Stinter is measured against (DESIGN.md §7). Each reproducer has a known cause
and a control that shares nothing.

| Program | Mode | What the threads share |
|---|---|---|
| `r1_partial.py` | `shared` | One module-level `functools.partial`, `SHARED` ([CPython issue 159157](https://github.com/python/cpython/issues/159157)) |
| `r1_partial.py` | `perthread` | Nothing: each thread builds its own partial over its own copy of the function |
| `r2_modern_di.py` | `shared` | One modern-di container and its cached `Service` ([modern-di issue 435](https://github.com/modern-python/modern-di/issues/435)) |
| `r2_modern_di.py` | `isolated` | Nothing: each thread builds its own type, provider and container |
| `r3_nearest.py` | `shared` | The module-level `points` and `query_point`, handed to every thread ([forum thread](https://discuss.python.org/t/slower-performance-with-disable-gil-on-threaded-nearest-neighbor-benchmark-10m-points/95365)) |
| `r3_nearest.py` | `own-query` | `points` only: each thread reads its own `array.array("d", query_point)` |
| `r3_nearest.py` | `own-all` | Nothing that costs: each thread also slices the points it searches for itself |
| `r4_ftscaling.py` | any `ftscalingbench` benchmark | Whatever that benchmark shares; R4 is the ones that don't scale on the interpreter at hand |
| `lib_pydantic.py` | `shared` | One pydantic `TypeAdapter` for a nested model, validating each thread's own JSON |
| `lib_pydantic.py` | `perthread` | Nothing of pydantic's: each thread builds its own adapter |
| `lib_msgspec.py` | `shared` | One msgspec JSON `Decoder` for a nested `Struct`, decoding each thread's own message |
| `lib_msgspec.py` | `perthread` | Nothing of msgspec's but the `Struct` types: each thread builds its own decoder |
| `lib_jinja2.py` | `shared` | One Jinja2 `Environment` and compiled `Template`, rendering each thread's own data |
| `lib_jinja2.py` | `perthread` | Each thread's own environment and template, but MarkupSafe's `Markup` class, which every escape goes through |
| `local_compute.py` | `local` | Nothing: each thread folds its own list of floats into a sum |
| `vendor/ftscalingbench.py` | those that scale | Nothing that costs: CPython's scaling benchmarks that scale 6x or more at 16 threads on the interpreter at hand |

Every program but `r3_nearest.py` and `vendor/ftscalingbench.py` takes the same arguments
and prints one line:

```bash
uv run python bench/r1_partial.py shared 2 8
```

```text
calls/s=5.05M  r1_partial shared, 8 threads, 2 s, CPython 3.15.2, GIL off
```

The arguments are the mode, the seconds each thread runs for, and the thread count. Every
thread warms up for 0.2 seconds first, then all of them start the measured run together.
The rate is calls per second, all threads added up.

`r4_ftscaling.py` takes the name of one of `ftscalingbench`'s benchmarks as its mode: a call
is one run of that benchmark's function at a work scale of 1, so `stinter curve` and
`stinter try` read it like the rest (`python bench/r4_ftscaling.py deepcopy 2 16`). The
`lib_` programs make thousands of calls a second, not millions, so the rate keeps three
significant figures (`calls/s=0.0428M`). The libraries are pinned in the `bench` dependency
group: pydantic 2.14.4 (pydantic-core 2.50.5), msgspec 0.23.0, Jinja2 3.1.6 and MarkupSafe
3.0.4, each with free-threaded wheels for 3.14 and 3.15.

`r3_nearest.py` does a set amount of work, a search over ten million points (`--points`
changes it), so it takes the mode and the thread count only: `python bench/r3_nearest.py
shared 8`. It prints the same `calls/s=` line, a call being one distance check, and only the
search is timed, not building the points. Its threads fight over `query_point`'s three floats,
which Stinter names, and wait for the lock of `points`, which it doesn't yet: reading an item
of a list only the main thread has touched falls back to the list's lock (DESIGN.md §9).

`vendor/ftscalingbench.py` is CPython's scaling benchmark, copied as published
([vendor/README.md](vendor/README.md)), and takes its own: `-t` for the thread count and the
names of the benchmarks to run. It prints how much faster each ran on that many threads than
on one. The benchmarks that scale on the interpreter at hand are controls; the rest are
findings. On 3.15 that is every one but `deepcopy`, which scales 1.9x at 16 threads because its
threads fight over the frozenset `copy._atomic_types`; Stinter names it. On 3.14, `descriptor`,
`enum_attr` and the two namedtuple benchmarks don't scale either.

```bash
uv run python -m stinter run -- python bench/local_compute.py local 2 16
uv run python -m stinter run -- python bench/vendor/ftscalingbench.py -t 16 object_cfunction generator
```

To see how a program scales, give it to `stinter curve` with `{threads}` where the thread
count goes:

```bash
uv run python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}
```

To see what a finding is worth, give the program to `stinter try` with the object the report
named. It measures the program as it is and with that object made immortal:

```bash
uv run python -m stinter try --immortal r1_partial:SHARED --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}
```

The fix for R1 is its `perthread` mode: a partial per thread over the thread's own copy of the
function.

`hunt.py` runs all of the above on every program, with the interpreter it is started by: each
curve as written and with its fix, `stinter run` at 16 threads, `stinter try --immortal` on
each finding a module global holds, `stinter run` again on the controls, and the R4 screen
over every `ftscalingbench` benchmark. It saves what it measured under `results/data/`, one
file per interpreter, draws the curves as SVG under `results/svg/` and rewrites
[`results/README.md`](results/README.md) from every data file there. A full run takes an hour
or two; `--only r1,jinja2` reruns some programs and keeps the rest, `--quick` checks that
every step runs, and `--redraw` rewrites the page without measuring.

```bash
uv run python bench/hunt.py --load 'powershell.exe -NoProfile -Command "(Get-CimInstance Win32_Processor).LoadPercentage"'
```

`--load` is any command that prints the processor load in percent; the page gives it for
each program. Under WSL2 the load that matters is Windows', hence `powershell.exe`.

modern-di is pinned to 3.4.0, the release of 2026-08-30, the day its issue was written, so
R2 keeps reproducing that code. At its own speed R2's threads wait for locks more than they
fight over counters, so Stinter's report for it is "No reference-count contention found",
or a few small findings, 1 to 6% of the CPU time each. It is the reproducer for lock waits,
which Stinter doesn't measure yet.
