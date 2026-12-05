# Results

Measured on 2026-12-04 on my laptop: Ryzen 9 8940HX (16 cores, 32 threads), WSL2 kernel
6.18.58.1 on Windows 11, CPython 3.15.2 free-threaded (uv's build), Stinter 0.0.1 at commit
`9e63f87`. Rates are millions of calls a second, all threads together. Every point is the
median of 5 two-second runs after one warm-up run.

The machine was doing other work at the time, so each part says what the processor load was
when it started. Programs that scale use every core they are given and lose the most when
other work takes some: the per-thread curve and the immortal column moved by tens of percent
between runs. The contended numbers barely moved.

## R1, before and after the fix

R1 is one module-level `functools.partial` called by every thread
([CPython issue 159157](https://github.com/python/cpython/issues/159157)). The fix is a
partial per thread over the thread's own copy of the function: the program's `perthread` mode.

```bash
uv run python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}
uv run python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py perthread 2 {threads}
```

| Threads | Shared partial | Speedup | A partial per thread | Speedup |
|---:|---:|---:|---:|---:|
| 1 | 28.25 | 1.00x | 33.07 | 1.00x |
| 2 | 9.34 | 0.33x | 68.80 | 2.08x |
| 4 | 5.49 | 0.19x | 122.15 | 3.69x |
| 8 | 4.17 | 0.15x | 203.62 | 6.16x |
| 16 | 2.90 | 0.10x | 255.14 | 7.72x |

Processor load when each curve started: 23% and 68%. **At 16 threads the shared partial runs
at 0.10 times its one-thread rate, and with the fix at 7.72 times.** Two other runs of the
fixed program that day gave 5.83x (192.98, load 23%) and 8.45x (330.72); the shared partial
gave 0.10x and 0.11x.

## What Stinter says the finding is worth

`stinter run` on R1 names the partial bound to `SHARED` and ends the finding with the command
below, to which I added `--rate`. It runs the program as it is and with `SHARED` and the three
fields the report lists under it made immortal, so their reference counts are never written.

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

Processor load: 14% at the start, 27% at the end. Two earlier runs, at 37% and 26%, gave 60.95x
(3.02 to 184.06) and 68.09x (3.13 to 213.13) at 16 threads. The "before" rate at 16 threads
was 3.02 to 3.13 in all three; what moved is how many cores the immortal runs were given.

The experiment and the fix agree: with the contention gone, by either route, 16 threads do
between 184 and 330 million calls a second on this machine, against 3 million.

## What the sampler costs

Each program at 16 threads, on its own and under `stinter run` at the default rate of 1
sampled call in 64. Four pairs each: two rounds in each of two runs, 25 minutes apart.

```bash
uv run python -m stinter curve --threads 16 --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}
uv run python -m stinter curve --threads 16 --rate 'calls/s=([\d.]+)M' -- python -m stinter run -- python bench/r1_partial.py shared 2 {threads}
```

| Program | On its own | Under Stinter | Change |
|---|---|---|---|
| R1, shared partial | 3.03, 3.07, 2.95, 3.05 | 3.07, 3.11, 3.13, 2.99 | +1%, +1%, +6%, -2% |
| R1, a partial per thread | 213.82, 136.23, 199.62, 144.81 | 203.75, 140.48, 220.23, 144.81 | -5%, +3%, +10%, 0% |
| R2, shared container | 0.99, 0.72, 0.97, 1.02 | 1.57, 1.27, 1.62, 1.68 | +59%, +76%, +67%, +65% |

Processor load when each pair started, in the table's order: 32%, 17%, 19%, 31% for the shared
partial; 39%, 18%, 27%, 44% for the partial per thread; 63%, 40%, 8%, 9% for R2.

**On R1 the sampler has no cost I can tell from noise**: the shared partial ran 2% faster
under it on average, and the target for this milestone was at most 10% slower. The per-thread
program's own rate moved between 136 and 214 with the machine's load, far more than any
difference between its two columns.

**R2 runs about two thirds faster under Stinter, and that is a defect, not a result.** A
profiler should not change what it measures. The cause is the pin: to name an object, Stinter
takes one reference to it once it has been sampled often enough, and keeps it until the
report. With `--no-pin` R2 runs at its own speed:

| R2 at 16 threads | Rate | Against its own |
|---|---|---|
| On its own | 0.97, 1.02 | |
| Under Stinter | 1.62, 1.68 | +67%, +65% |
| Under Stinter with `--no-pin` | 1.02, 1.03 | +5%, +1% |

The cause is in [DESIGN.md](../../DESIGN.md) section 9: the interpreter's lock-free read
gives up on an object whose shared count field is exactly zero, modern-di's slot reads then
take a lock, and one more shared reference keeps the field off zero.

### Naming without the pin

Since then Stinter names objects by matching the ones still alive when the program ends, and
pins only an object a pin can't change the reading of (DESIGN.md section 4.4). `--pin` is
the old behaviour, for objects the program drops before it ends. Measured on 2026-12-04, same
machine, CPython 3.15.2, 16 threads, 2 seconds, median of 5 interleaved runs, processor load
11 to 28%, in millions of calls a second:

| At 16 threads | R1, shared partial | R2 |
|---|---|---|
| On its own | 3.23 | 1.17 |
| Under Stinter | 3.29 (+1.9%) | 1.18 (+0.9%) |
| Under Stinter with `--no-pin` | 3.33 (+3.1%) | 1.13 (-3.4%) |
| Under Stinter with `--pin` | 3.27 (+1.2%) | 1.75 (+50%) |

R1's finding names `SHARED` and its three fields in every mode. At its own speed R2 has no
finding, or one or two at the edge of the thresholds: its threads wait for locks more than
they fight over counters.
