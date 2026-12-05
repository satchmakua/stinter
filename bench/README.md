# bench

The programs Stinter is measured against (DESIGN.md §7). Each reproducer has a known cause
and a control that shares nothing.

| Program | Mode | What the threads share |
|---|---|---|
| `r1_partial.py` | `shared` | One module-level `functools.partial`, `SHARED` ([CPython issue 159157](https://github.com/python/cpython/issues/159157)) |
| `r1_partial.py` | `perthread` | Nothing: each thread builds its own partial over its own copy of the function |
| `r2_modern_di.py` | `shared` | One modern-di container and its cached `Service` ([modern-di issue 435](https://github.com/modern-python/modern-di/issues/435)) |
| `r2_modern_di.py` | `isolated` | Nothing: each thread builds its own type, provider and container |

Every program takes the same arguments and prints one line:

```bash
uv run python bench/r1_partial.py shared 2 8
```

```text
calls/s=5.05M  r1_partial shared, 8 threads, 2 s, CPython 3.15.2, GIL off
```

The arguments are the mode, the seconds each thread runs for, and the thread count. Every
thread warms up for 0.2 seconds first, then all of them start the measured run together.
The rate is calls per second, all threads added up.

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
function. [`results/`](results/README.md) has the measured curves for all three.

modern-di is pinned to 3.4.0, the release of 2026-08-30, the day its issue was written, so
R2 keeps reproducing that code. At its own speed R2's threads wait for locks more than they
fight over counters, so Stinter's report for it is "No reference-count contention found",
or one finding at the edge of the thresholds. It is the reproducer for lock waits, which
Stinter doesn't measure yet.
