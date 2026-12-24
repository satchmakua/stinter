# Stinter — Design

> Run a threaded Python program under Stinter and it names the shared objects whose
> reference counts the threads fight over, the lines that touch them, and what it is worth
> to fix each one, measured rather than guessed.

**Status:** Designed 2026-12-02; building since 2026-12-04, M0 built ([ROADMAP.md](ROADMAP.md) says how far). · **Language:** Rust core,
Python command line · **Stack target:** free-threaded CPython 3.14 and 3.15 on Linux x86-64 and
aarch64, shipped as a PyPI wheel

Name: **Stinter**. On a medieval common, the stinter set each commoner's *stint*: how many
animals they could put on the shared pasture, so nobody grazed it bare. Here threads are the
commoners and a shared Python object is the pasture. Alternate: Narrows. Checked 2026-12-02:
no `stinter` on PyPI or crates.io; on GitHub, three small unrelated repositories (a 2016
Laravel tool with 2 stars, two empty ones).

**This is the single source of truth** for what Stinter is and why it is built this way. When
the design and the code disagree, the design wins, or this doc is wrong and gets fixed first.

Every claim about another tool or about CPython's internals links its source. Facts were
checked on 2026-12-02 unless a date says otherwise. Numbers marked *measured* come from my
own runs on 2026-12-02 (section 4).

---

## 1. Concept

### 1.1 The problem, in plain words

Python 3.13 and later can be built without the GIL (the global interpreter lock, which let only
one thread run Python code at a time). In this *free-threaded* build, threads run Python in
parallel, and Python 3.14 made the build officially supported
([PEP 779](https://peps.python.org/pep-0779/)). Many threaded programs still get
no faster, or get slower, as threads are added.

The most common hidden cause is **reference-count contention**. Every Python object carries a
counter of how many places refer to it. Passing an object to a function, storing it, or calling
it adds one; letting go subtracts one. In the free-threaded build each object has an owning
thread. The owner updates a private counter cheaply; every other thread must update a second,
shared counter with an atomic instruction
([refcount.h](https://github.com/python/cpython/blob/3.15/Include/refcount.h),
[the free-threading howto](https://docs.python.org/3.15/howto/free-threading-python.html)).
When many threads do that to the same object at once, the processor cores pass the same 64-byte
piece of memory (a *cache line*) back and forth between them, and each update waits for it.
The program spends its time moving one counter between cores.

Nothing in the program says so. The code looks parallel; a CPU profiler shows time spent
"inside" ordinary interpreter functions. What I need to know is *which object*, *which lines*,
and *what fixing it would buy*. No existing tool says that (section 1.3).

### 1.2 What it looks like

```sh
python3.15t -m pip install stinter
python3.15t -m stinter run -- python3.15t app.py --workers 16
```

The program runs as usual. At the end Stinter prints, for each contended object, its type, where
it was created or which global name holds it, how many threads used it at once, how much of
the threads' time went to its counter, the lines in each thread that took and dropped
references to it, and the fix that fits that kind of object. Then:

```sh
python3.15t -m stinter try --immortal app:SHARED_CONFIG -- python3.15t app.py --workers {threads}
```

reruns the program at 1, 2, 4, 8 and 16 threads with that one object made *immortal* (its
counter never written again), and prints the before and after throughput. That is the number
a fix is worth, before anyone writes the fix.

### 1.3 Is the gap real? The survey

My first look at this idea rested on a forum quote and two searches. I checked deeper. In
summary: **every existing tool either shows where time goes by function, or shows contended
memory by address, and none of them names the Python object.** People today find these
objects by guessing and then testing the guess by hand with `ctypes` (CPython issue 159157 and
modern-di issue 435 both did exactly that). The gap is real. The closest thing to a fix is
CPython growing its own detector; section 9 covers that risk.

| Tool | What it shows today | What it doesn't |
|---|---|---|
| The forum thread that started this ([discuss.python.org, June 2025](https://discuss.python.org/t/slower-performance-with-disable-gil-on-threaded-nearest-neighbor-benchmark-10m-points/95365)) | Steering Council member Thomas Wouters, 2025-06-13: no ready-to-use tools to detect reference-count contention yet, "but it's something that's being looked at". Core developer Neil Schemenauer found the cause by reading a samply flame graph: time in `_Py_DecRefShared`. | Seventeen months later I found no such tool shipped. |
| CPython issue [159157](https://github.com/python/cpython/issues/159157) (opened 2026-10-10, open) | A `functools.partial` shared by 24 threads: 6.37x speedup on 3.14.3, 0.20x on 3.15.0rc3 (calls per second fall as threads are added). Cause: a use-after-free fix made `partial_vectorcall` take and drop references to the partial's fields on every call. | Found by hand: the author made the objects immortal with `ctypes` and saw 5.43x return. No profiler named. |
| CPython issue [162227](https://github.com/python/cpython/issues/162227) (opened 2026-11-18, fixed 2026-11-25) | `format(x, spec)` on each thread's own ints: time per call grows 6.26x from 1 to 6 threads on 3.15.2. Cause: `PyObject_Format` takes and drops a reference to the type's shared `__format__` descriptor on every call. | Found by reading a macOS `sample` profile and then the C source. The contended object is held by a type, not by the program's own code. |
| modern-di issue [435](https://github.com/modern-python/modern-di/issues/435) (opened and closed 2026-08-30, "won't fix") | Resolving the same singleton from 4 threads: 0.64x; a plain shared `dict.get`: 0.28x. | Found by a thread-isolation sweep and a `ctypes` experiment. Closed because the only lever they had, immortalization, can't ship from Python code. |
| Quansight, [Scaling NumPy on Free-Threaded Python](https://labs.quansight.org/blog/scaling-numpy-on-free-threaded-python) (Kumar Aditya, 2026-07-29) | Three kinds of bottleneck: lock contention, reference-count contention on shared global objects (NumPy's default memory handler `PyCapsule`), and allocator contention. Found with samply flame graphs. Fixes made NumPy's reproducer about 30 times faster at 32 threads, and added `PyUnstable_SetImmortal` to CPython 3.15. | Names functions, not objects. Each object was identified by an expert reading C code. |
| [py-free-threading.github.io](https://py-free-threading.github.io/) (the community porting guide) | Its [profiling page](https://py-free-threading.github.io/profiling/) recommends samply (or perf, or dtrace). Its [debugging page](https://py-free-threading.github.io/debugging/) covers race-finding tools: ThreadSanitizer, pytest-run-parallel. | No page on finding contention; no dedicated tool named. |
| Meta's [ft_utils](https://facebookincubator.github.io/ft_utils/local_api.html) | Fixes, not detection: `LocalWrapper` gives each thread a handle so the wrapped object's count stays thread-local; `ConcurrentDict` and atomics for shared state. | Tells you how to fix a contended object once you know which one. |
| [cereggii](https://github.com/dpdani/cereggii) | Same role: `ThreadHandle`, used in the forum thread to take the nearest-neighbour benchmark from 3.61 s to 0.83 s. | Same. |
| CPython [`Tools/ftscalingbench`](https://github.com/python/cpython/tree/main/Tools/ftscalingbench) | 28 micro-benchmarks run on one thread and on N threads; prints "Nx faster" or "Nx slower" per benchmark. CPython's own regression check. | A benchmark, not a profiler: says *that* a pattern doesn't scale, not *why* in someone else's program. |
| [`perf c2c`](https://man7.org/linux/man-pages/man1/perf-c2c.1.html) (Linux) | Samples loads and stores with their data addresses and reports the cache lines that bounce between cores (HITM: a load hit a line another core had modified), with the instructions involved. Exactly the hardware truth. On AMD it needs IBS (Instruction-Based Sampling) and works only per-CPU, not per process ([AMD support patches](https://lore.kernel.org/lkml/20220525093938.4101-1-ravi.bangoria@amd.com/)); not supported on Zen 3 ([perf-amd-ibs](https://man7.org/linux/man-pages/man1/perf-amd-ibs.1.html)). | Addresses and C instructions only: no Python objects, no Python lines. Needs bare-metal Linux with IBS or Intel PEBS; *measured*: fails in WSL2 (section 4). |
| [samply](https://github.com/mstange/samply) (0.13.1, 2025-02-01; repository active 2026-11-23) | The guide's recommended profiler: per-thread flame graphs in the Firefox Profiler, Python frames on Linux with `-X perf`. | Shows `_Py_DecRefShared` or `partial_vectorcall` as hot; can't say on which object. |
| [py-spy](https://github.com/benfred/py-spy/releases/tag/v0.4.4) (0.4.4, 2026-11-19, added free-threaded support) | Samples Python stacks from outside the process. | Sees where threads are, not which objects' counters they write. |
| CPython 3.15's [`profiling.sampling`](https://docs.python.org/3.15/library/profiling.sampling.html) (Tachyon) | New in 3.15: wall, CPU, GIL and exception modes; flame graphs, heat maps, per-thread views. | No mode for contention or reference counts. |
| [Scalene](https://github.com/plasma-umass/scalene/releases) (2.3.0, 2026, free-threaded support) | Line-level CPU, memory and GPU time, per thread. | No contention or object attribution. |
| [memray](https://bloomberg.github.io/memray/changelog.html) (1.18.0, free-threaded 3.14) | Memory allocations and who made them. | Allocation, not contention. |
| [Coz](https://github.com/plasma-umass/coz) (causal profiler) | Predicts what speeding up a line is worth, for C, C++ and Rust. | Its README says it does not support interpreted languages such as Python, and likely never will. |
| Intel [VTune](https://www.intel.com/content/www/us/en/docs/vtune-profiler/user-guide/2026-1/python-code-analysis.html) (2026.1) | For Python: Hotspots, Threading, and Memory Consumption (Linux) analyses. | No Python object mapping for contended memory. |
| AMD [uProf](https://www.amd.com/en/developer/uprof.html) (5.3, June 2026) | IBS sampling on AMD; release 5.2 (2025-12-11) added Python application profiling, listed for Python 3.10, through its Hotspots configuration. | No free-threaded build mentioned; no object mapping. |
| CPython's statistics build (`--enable-pystats`, [pystats.h](https://github.com/python/cpython/blob/3.15/Include/cpython/pystats.h)) | Totals of reference-count increments and decrements across the whole run. | A special interpreter build; totals only, no objects. |

**Decision: build it.** Stinter is new work, not an improvement to one of these. Section 2.4 says
why none of them is the right base.

**Checked again on 2026-12-04, before M0.** No detector has shipped or been proposed. I
searched:

- the CPython tracker: issues and pull requests updated since 2026-11-15 that mention
  reference-count contention, a contention profiler, `_Py_DecRefShared` or `PyRefTracer`, and
  every issue labelled `topic-free-threading` opened since 2026-11-25;
- discuss.python.org: posts since 2026-10-01 on reference-count contention, contention
  profiling and free-threaded scaling;
- CPython's `main` branch: `profiling.sampling` still has wall, CPU, GIL and exception modes
  only, and What's New in 3.16 lists nothing on contention;
- GitHub repositories, for a third-party tool.

Quansight's tracking issue for scaling tools
([free-threaded-compatibility 117](https://github.com/Quansight-Labs/free-threaded-compatibility/issues/117))
has had no activity since 2024-11-22. The one new scaling report, CPython issue 162227 in the
table above, was again diagnosed by hand. The scope stands as written.

### 1.4 Engineering pillars

1. **Seeing the shared counter writes without slowing them down.** The thing being measured is
   a few nanoseconds of contention, millions of times a second. A probe that costs more than
   the event changes the program it measures: the kernel's uprobes cost a 5x slowdown in my
   test (section 4). Stinter patches one interpreter function in memory and samples 1 call in 64
   (section 4.2).
2. **From a pointer to a name a person recognises.** A raw address is useless. The report must
   say "the `functools.partial` bound to `SHARED` in `partial_toy.py`, line 19", with the lines
   in each thread that touch it, without ever dereferencing a pointer to an object that might
   be dead (section 4.4).
3. **Telling contention from mere sharing, and putting a number on it.** An object used by one
   worker thread but created by the main thread takes the same slow path without any fight
   (*measured*, section 4). Only objects used by several threads at once, at a cost well above
   the uncontended cost on this machine, are findings. And the gain from a fix is measured by
   rerunning with the object made immortal, not estimated from a model (section 6.5).

---

## 2. Goals / Non-goals

### 2.1 Goals

- **G1. Names the object.** On every reproducer in the benchmark (section 7), the first finding
  is the object a human expert identified, with its type, its creation site or global name, and
  the lines that touch it.
- **G2. No false alarms.** Zero findings on the control programs, and none on any
  `ftscalingbench` benchmark that scales to at least half the thread count.
- **G3. Cheap.** At most 5% fewer operations per second at 16 threads with Stinter attached, on
  every reproducer.
- **G4. A measured number for each fix.** `stinter try` prints the throughput curve with and
  without the object made immortal, at 1, 2, 4, 8 and 16 threads.
- **G5. Runs where people run Python.** No root, no kernel module, no hardware counters, no
  special interpreter build: works in containers, CI runners, cloud VMs and WSL2.
- **G6. Receipts.** At least one fix found with Stinter is merged upstream in a real library,
  with before and after curves published.

**It has failed if** a library maintainer runs it on a program that doesn't scale, it names
nothing or names the wrong thing, and they go back to samply.

### 2.2 Non-goals (v1)

- **Lock contention and allocator contention.** Quansight lists both beside reference counts.
  v1 reports reference-count contention only; lock contention on objects' built-in mutexes is
  the first thing after v1 (M7), because the same mechanism sees it (section 9). Allocator
  contention is out: it shows up in any CPU profiler as time in `malloc` and `free`, and there
  is no object to name. CPython 3.15 already routes raw allocations through mimalloc on this
  build ([What's New in 3.15](https://docs.python.org/3.15/whatsnew/3.15.html)).
- **False sharing between different objects** (two objects' fields on one cache line). Only
  the hardware mode (M5) can see it; v1 reports it there as a note, not a finding.
- **Windows and macOS.** Section 3.2.
- **GIL builds and Python 3.13t.** With the GIL there is no contention of this kind. 3.13's
  free-threaded build was experimental and its internals differ.
- **Attaching to a running process.** v1 starts the program itself. Attaching needs eBPF uprobes
  (Linux, root, 5x slowdown) and is a later feature.
- **Fixing code automatically.** Stinter suggests and measures. It never edits the program.
- **A causal model of speed-ups** (what Coz does for C). The `try` experiment measures one
  object at a time instead.
- **A graphical interface.** Text and JSON. The JSON is stable so a viewer can come later.
- **PyPy, GraalPy, or C extensions' own atomics.** CPython's object counters only.

### 2.3 Constraints

- One maintainer, in spare hours. The native part stays small: one patched function, one ring
  buffer per thread, one collector thread.
- My machine: a 16-core Ryzen 9 8940HX (Zen 4), Windows 11, WSL2 with Ubuntu 26.04.1. Everything
  in v1 must be developable and testable there; only M5 needs Linux booted directly.
- A public MIT repository.

### 2.4 Build on what?

| Candidate | Why not the base |
|---|---|
| samply | A Rust sampler built on the kernel's `perf_event` interface and on ETW on Windows. It sees the process from outside, by timer. Reference-count writes are invisible to it except as time spent in a function; adding object identity would mean adding an in-process component it was never designed to have. |
| py-spy | Reads the target's memory from outside, by timer. It can read objects, but it can't see which object a thread is about to write, because the pointer lives in a register for a few nanoseconds. Same vantage problem. |
| CPython's `profiling.sampling` | Same out-of-process design as py-spy. A contribution would also ride CPython's release train: features land in 3.16 at the earliest (feature freeze 2027-05-04, release 2027-10-05, [PEP 826](https://peps.python.org/pep-0826/)), which helps no one on 3.14 or 3.15. |
| `perf c2c` | The right tool for hardware truth, and Stinter uses it as one, as an external program (M5). Not usable as the main mechanism: needs bare metal with IBS or PEBS. |
| Forking a hook library (Frida) | [frida-gum](https://crates.io/crates/frida-gum) (0.17.2) can intercept functions on every platform, but its general interceptor adds work on every call and pulls in a large prebuilt library. Stinter needs exactly one hook with a fast path of a few instructions. It stays the fallback if aarch64 patching proves harder than planned. |

**Decision:** a new tool. It reuses CPython's own debug offsets table (the one py-spy and
Tachyon read) to find the current Python frame, and `perf c2c` as an external program for
verification. Once it works, I offer CPython a small supported hook (section 9) so a future
Stinter doesn't need to patch machine code.

---

## 3. Tech stack

Versions are the current releases on 2026-12-02.

| Layer | Choice | Why |
|---|---|---|
| In-process sampler (the *tap*) | **Rust** (stable), built as a Python extension with **PyO3 0.30** | The fast path runs inside every thread of the target, millions of times a second: no allocation, no locks, no Python. PyO3 supports free-threaded builds. |
| Code patching, x86-64 | **iced-x86 1.22** | Decodes the first instructions of `_Py_DecRefShared` and re-encodes them, with their branches fixed up, in the trampoline. *Measured*: in 3.15.2 the function's first 20 bytes include a conditional jump to a `.cold` section, so relocation is not optional (section 4.1). |
| Code patching, aarch64 | Hand-written: one `b` to a page mapped within its 128 MB reach, which holds an absolute branch to the hook (`ldr x16, #8; br x16; .quad hook`) and the one displaced instruction, relocated | Fixed-width instructions make this small, and the way back into the function has to be a direct jump: code built with branch protection takes an indirect jump only at a landing pad, and a `ret` used as a jump costs a mispredicted return on every call. frida-gum is the fallback. |
| Symbols | **object 0.41** and `dl_iterate_phdr` | Turn return addresses into C function names (`partial_vectorcall`) for the report. The loader says which file an address belongs to; the name comes from that file's full symbol table, because `partial_vectorcall` is private to the interpreter and `dladdr` only knows exported names. |
| Command line, report, experiments | **Python 3.14+**, standard library only (`argparse`, `json`, `ctypes`, `tracemalloc`, `gc`) | Runs inside the target interpreter, so it can look up the objects it found. No dependencies to install into someone's free-threaded environment. |
| Charts for the benchmark | **matplotlib**, in the `bench` dependency group only | SVG curves for the README and the results page. |
| Build | **maturin 1.16** | Builds the Rust extension and the Python package into one wheel. |
| Wheels | `cp314-cp314t` and `cp315-cp315t`, `manylinux_2_28` x86_64 and aarch64 | One wheel per interpreter, built in the `manylinux_2_28` image on a runner of its own processor: never cross-compiled, never under emulation. Not the new free-threaded stable ABI (`abi3t`, [PEP 803](https://docs.python.org/3.15/whatsnew/3.15.html)): the tap depends on per-version internals anyway. |
| Publishing | PyPI through GitHub Actions Trusted Publishing | No tokens. |
| Tests | `cargo test`, **pytest**, the benchmark suite as an acceptance test | Section 6.8. |
| CI | GitHub Actions, `ubuntu-24.04` and `ubuntu-24.04-arm`, interpreters from **uv** (python-build-standalone) | uv installs `3.14t` and `3.15t` in seconds, and its builds are what I measured on. |
| Licence | **MIT** | |

### 3.1 Supported Pythons

Free-threaded CPython **3.14** (3.14.0 and later) and **3.15** (3.15.0 and later): the
`python3.14t` and `python3.15t` builds from python.org, distribution packages, uv and
conda-forge. The builds it has been run on are uv's of 3.14.10, 3.14.11, 3.15.2 and 3.15.3, and
pypa's (the interpreters in the `manylinux_2_28` images) of 3.14.10 and 3.15.2; the others are expected to work and untried, and
`doctor` says whether one can be patched. **3.16** from its first beta (2027-05-04, [PEP 826](https://peps.python.org/pep-0826/)),
tested against alphas in CI from 3.16.0a3 (2026-12-15).

On startup the tap checks `sysconfig.get_config_var("Py_GIL_DISABLED")` and
`sys._is_gil_enabled()`. On a GIL build, or when an extension has switched the GIL back on, it
exits with: "This interpreter is running with the GIL, so threads can't contend on reference
counts. Run under python3.14t or python3.15t with the GIL off."

A debug build (`--with-pydebug`, or anything else that defines `Py_REF_DEBUG`) is refused
too. There `Py_DECREF` drops a shared reference through `_Py_DecRefSharedDebug`, which takes
the file and line as well
([`refcount.h`](https://github.com/python/cpython/blob/v3.15.2/Include/refcount.h#L342-L363)),
so the function the tap hooks is hardly ever called and a report would say a program shares
nothing. The check is `hasattr(sys, "gettotalrefcount")`, which only such a build has.

### 3.2 Platforms

**v1: Linux x86-64 and aarch64, glibc.** That includes WSL2, containers, CI runners and cloud
VMs, because the tap needs no hardware counters (G5).

**Native Windows is not in v1.** The tap patches machine code; Windows needs a second patcher
(the Windows x64 calling convention passes the first argument in `rcx`, not `rdi`;
`VirtualProtect` instead of `mprotect`), a second CI target, and it has no hardware mode. My own
machine runs the Linux build through WSL2. python.org ships free-threaded Windows builds, so
Windows is the first port after v1 (M8).

**macOS is not in v1** either: macOS restricts changes to the code pages of signed programs,
and whether the common Python builds there allow the patch needs testing on a Mac I don't own.

---

## 4. Platform truth and the detection mechanism — get these exactly right

### 4.1 What I measured on my machine

All on 2026-12-02: WSL2 kernel 6.18.58.1, Ubuntu 26.04.1, perf 7.0.14 (package `linux-perf`; the
`linux-tools-generic` package for kernel 7.0 has no `perf` binary), bpftrace from Ubuntu,
CPython 3.15.2 and 3.14.10 free-threaded builds from uv. The probe scripts were throwaway; the
results are here.

| Check | Result |
|---|---|
| Performance counter devices in `/sys/bus/event_source/devices` | `cpu`, `software`, `tracepoint`, `kprobe`, `uprobe`, `breakpoint`, `msr`. **No `ibs_op` or `ibs_fetch`.** The kernel log says "Performance Events: Fam17h+ core perfctr, AMD PMU driver". |
| Core counters: `perf stat -e cycles,instructions,cache-references,cache-misses` | **Work.** |
| AMD core events in `perf list` | **Listed and counting**, including `ls_any_fills_from_sys.local_ccx` (cache lines filled from another core's cache in the same core complex). |
| `perf mem record`, `perf c2c record`, with and without `-a` (all CPUs, which AMD needs) | **Fail:** "no PMU supports the memory events". `perf record -e ibs_op//` is rejected. |
| `perf record -g` with `python -X perf` | **Works**: Python functions appear by name in the C stacks. |
| uprobes and eBPF (bpftrace) on `_Py_DecRefShared` | **Work, with two catches.** uv's builds link libpython into the `python3.15t` executable, so a probe on `libpython3.15t.so` never fires; it has to name the executable. And the cost: with an entry probe, the 8-thread reproducer fell from 3.19M to about 0.63M calls a second (5x slower); with entry and return probes, to about 0.38M (8x). |

So in WSL2 on this Ryzen: core counters yes, data-address sampling no, uprobes yes but too
heavy to measure with. **`perf c2c` needs Linux booted directly** (the 8940HX is Zen 4, which
the IBS support covers; Zen 3 is the generation the man page excludes). That is M5, and only
M5.

**The reproducer**, CPython issue 159157's shape: one module-level `functools.partial(f, 1)`,
each thread calls it in a tight loop, 2 seconds per point after a warm-up. Calls per second,
all threads together (*measured*):

| Threads | 3.15.2, shared partial | 3.15.2, a partial per thread over its own copy of `f` | 3.15.2, shared partial made immortal | 3.14.10, shared partial |
|---|---|---|---|---|
| 1 | 17.3M | 16.9M | 23.1M | 5.0M |
| 2 | 8.0M (0.46x) | 31.6M (1.87x) | 43.7M (1.90x) | 13.5M |
| 4 | 5.4M (0.31x) | 60.3M (3.57x) | 76.3M (3.31x) | 27.5M |
| 8 | 3.0M (0.18x) | 103.2M (6.10x) | 133.8M (5.81x) | 43.7M |
| 16 | 3.0M (0.17x) | 149.3M (8.83x) | 182.7M (7.92x) | 105.9M |

The 3.14.10 column was a first run with no warm-up and one second a point, so its single-thread
figure is low and its ratios are not to be relied on: measured again with a warm-up and five
samples a point, R1 on 3.14.10 falls to 0.23x at 16 threads
([bench/results](bench/results/README.md)). The issue's
regression reproduces on my machine, and making the one object immortal (by hand, with
`ctypes` and CPython's internal `_Py_SetImmortal`) takes 16 threads from 3.0M to 182.7M calls a
second: **61 times the throughput.**

**The counters tell the story without IBS.** `ls_any_fills_from_sys.local_ccx` over a 2-second
run (*measured*): 0.77M fills for 33.4M calls on 1 thread (0.02 per call); 104.4M fills for
6.9M calls on 8 threads (**15 per call**). Sampling that event put 63% of the fills in
`partial_vectorcall` and 25% in `_Py_DecRefShared`. That says *which C functions*, and that
cores are trading cache lines. It cannot say *which object*. That is the gap, seen on this
machine.

**Sharing is not contention** (*measured*): in the per-thread-copy run, each partial is created
by the main thread and used by one worker, so every decrement takes the shared path. The probe
counted 71,000 to 84,000 shared-path decrements per object, and the program scaled 8.8x. A tool
that ranked objects by shared-path count would flag these. Stinter must not.

### 4.2 The mechanism: a sampled hook on the shared-count path

The options, and what each is for:

| Mechanism | Verdict | Role |
|---|---|---|
| Hardware sampling of cache lines written by several cores (`perf c2c`, AMD IBS, Intel PEBS) | Ground truth, but needs bare metal with IBS or PEBS: not WSL2, not most cloud VMs, not macOS or Windows. Gives addresses, not objects. | **Verification** (M5): the benchmark's accuracy check, and `stinter verify` for people on bare-metal Linux. |
| Probes on the shared path from outside (uprobes, eBPF) | Works without patching anything, but 5x slower on the reproducer (*measured*), and the probe's own trap changes the timing it measures. | **Later**: attaching to a running process. |
| USDT markers | CPython's DTrace and SystemTap markers cover function entry and return, garbage collection and imports, not reference counts. | None. |
| An instrumented interpreter build (`--enable-pystats`, or a patched build) | Would see every write, inline ones included, but nobody runs their program on a special build. | None, except CI tests of Stinter itself if needed. |
| `sys.monitoring` | Reports Python-level events (calls, lines, branches). Reference counts happen below it, in C. | None. |
| **An in-process hook on `_Py_DecRefShared`** | Sees the exact object pointer, the thread and the Python frame, for the cost of a jump and a counter on unsampled calls. No root, no hardware counters. | **Primary.** |

**Why `_Py_DecRefShared` is the right place.** In the free-threaded build, `Py_DECREF` on an
object the current thread doesn't own calls the out-of-line function `_Py_DecRefShared(op)`,
which runs a compare-and-swap loop on `op->ob_ref_shared`
([refcount.h](https://github.com/python/cpython/blob/3.15/Include/refcount.h),
[object.c](https://github.com/python/cpython/blob/3.15/Objects/object.c)). Its one argument is
the object. It is exported from the interpreter (`PyAPI_FUNC`) because every compiled extension
module's `Py_DECREF` calls it, so its name and signature hold for a whole minor version. It is
present in 3.14.10 and 3.15.2 (*measured* with `nm`). The increment side is different:
`Py_INCREF` on a non-owned object is an inline `atomic add` in the caller, with no function to
hook. Stinter therefore measures decrements and treats increments as their mirror image: in a
contended loop each thread takes a reference and drops it, so the two counts match.

**What the hook does.** At startup the tap finds `_Py_DecRefShared` with `dlsym`, decodes its
first instructions, copies enough of them (at least 5 bytes on x86-64, one instruction on
aarch64, the second if the first is a branch-protection landing pad) into a
trampoline with their branches re-targeted, and overwrites the function's start with a jump to
the hook. The page is made writable for the write and restored to read-and-execute after.

```text
_Py_DecRefShared:                  (patched entry)
    jmp  stinter_hook

stinter_hook:                      (fast path: every call)
    dec  qword ptr fs:[countdown]  ; this thread's countdown, in thread-local storage
    jnz  original                  ; not sampled: run the real function
    jmp  stinter_sample            ; 1 in N calls

original:                          (the displaced instructions, relocated)
    mov  rax, [rdi+0x10]           ; e.g. 3.15.2's first instructions
    ...
    jmp  _Py_DecRefShared+20       ; back into the real function
```

`stinter_sample`, written in Rust, runs on about 1 call in 64:

1. If this thread is already inside a sample (the real function freed something and that
   decremented another object), go straight to `original`.
2. Read the time stamp counter, the object's type pointer (`op->ob_type`, at offset 24), the
   caller's return address, and the current Python frame: thread state from
   `PyThreadState_GetUnchecked()`, then `current_frame`, `f_executable` (the code object) and
   `instr_ptr`, at the offsets the running interpreter publishes in its own
   `_Py_DebugOffsets` table ([pycore_debug_offsets.h](https://github.com/python/cpython/blob/3.15/Include/internal/pycore_debug_offsets.h),
   [PEP 768](https://peps.python.org/768)). The instruction pointer is turned into an offset
   on the spot. In the free-threaded build each thread runs its own copy of a code object's
   bytecode ([`co_tlbc`](https://github.com/python/cpython/blob/3.15/Include/cpython/code.h)),
   so the pointer means nothing without the address of that thread's copy, and the copy can
   be gone by the time the program ends. The tap reads the copy's address from the code
   object through the frame's `tlbc_index`. That is a read of an object the running frame
   itself holds a reference to, on the frame's own thread; it is not an address kept for
   later, so section 4.4's rule stands. If the current frame runs no Python code (the
   interpreter's entry frame), the tap looks up to four frames further out.
3. If the object is on the *hot list*, not yet pinned, and a pin can't change how it is read,
   pin it (section 4.4).
4. Call the real function through the trampoline, read the time stamp counter again, and write
   one record to this thread's ring buffer.
5. Reset the countdown to a random number drawn so that the average is N (a geometric
   distribution), so the sampling never falls into step with a loop.

```rust
/// One sampled call to `_Py_DecRefShared`. 56 bytes; written only by its own thread.
#[repr(C)]
pub struct Sample {
    pub obj: u64,     // the PyObject* being released
    pub ty: u64,      // obj->ob_type, read before the call
    pub code: u64,    // the current Python frame's code object, or 0 outside Python code
    pub instr: u64,   // offset of that frame's current instruction in its bytecode, in bytes
    pub caller: u64,  // return address: which C function dropped the reference
    pub tsc: u64,     // time stamp counter at entry
    pub cycles: u32,  // time stamp ticks spent inside the real _Py_DecRefShared
    pub tid: u32,     // OS thread id
}
```

Each thread gets a ring buffer of 65,536 records (3.5 MiB), single producer, single consumer. A
collector thread written in Rust, which never touches Python, drains every ring every 10 ms into
per-object tables. A full ring drops samples and counts the drops; the report prints the drop
count, which should be zero.

**Default rate: 1 in 64.** On the reproducer at 8 threads that is about 140,000 samples a second
across all threads; at about 100 ns each that costs about 14 ms of CPU a second across 16
threads, well under G3's 5%. The unsampled path adds a jump, a decrement and a branch, around
1 ns, to a function that takes tens to hundreds of nanoseconds when contended. `--rate` changes
N.

### 4.3 From samples to findings

For each object address the collector keeps: sampled calls; the set of threads; the sampled
cycles (median and sum); the 10 ms windows in which it appeared, and in how many of those two or
more threads sampled it; and a table of (code object, instruction pointer, caller) to counts.

**Calibration.** At startup, once every check has passed and before the patch is written, the
tap times 100,000 shared-path decrements on a fresh object that only the starting thread
touches, with the same two reads of the time stamp counter that time a sample. The median is
this machine's *uncontended* cost. The two reads are also timed with nothing between them: that
is what the timing adds to every sample. *Measured* on 2026-12-04 on my Ryzen 9 8940HX under
WSL2: 23 or 24 ticks for both. The counter there moves in steps of about 24 ticks (10 ns), so
one step is the floor of any single timing, and medians come out as multiples of it.

**On aarch64 the two figures are means.** The counter there is the virtual counter
(`cntvct_el0`), and its rate belongs to the machine, not to the processor's clock: 1 GHz from
Armv8.6 on, and before that whatever the chip's maker chose
([QEMU's note on its own default](https://github.com/qemu/qemu/blob/v10.2.0/target/arm/cpu.c#L1639-L1650),
which was 62.5 MHz, a tick every 16 ns). Where a tick is longer than the call it times, most
timings read 0 and a median says nothing. A mean still comes out right over 100,000 calls, as a
fraction of a tick. So on aarch64 the uncontended cost and the timing's own cost are means,
taken the way a sampled object's is: a timing over the 50 µs ceiling is left out. x86-64 keeps
its medians, which the thresholds below were set with. *Measured* on 2026-12-08 under
`qemu-aarch64` 10.2.1, which is emulation, so no timing from it is a result: the counter
reports 1 GHz and moves in steps of about 1 µs, 970,125 of 1,000,000 back-to-back reads were
0 ticks apart, and both medians came out 0.

*Measured* on 2026-12-08 on GitHub's `ubuntu-24.04-arm` runner (Neoverse-N2, 2 CPUs, CPython
3.15.2 and 3.14.10, three CI runs): the counter reports 1 GHz to within 0.01%, the timing
alone averages 13.3 to 13.5 ticks and the uncontended decrement 13.4 to 14.0. Nearly all of
the baseline is the timing itself, so the 1.5x bar there means a drop that averages about 20
ticks, 6.7 ns more than it costs alone. R1 passes it at 2, 4 and 8 threads on both
interpreters, at 1.7x to 3.4x (23 to 45 ticks a drop). Nothing else does: R2's objects read
1.01x to 1.73x and are each under 0.5% of the CPU time, R3's query point reads 1.01x to 1.05x
on those two CPUs, and the controls share nothing. The bar stays 1.5x on aarch64.

**An object is a finding when all of these hold:**

```python
# stinter/findings.py
MIN_SAMPLES = 200          # enough to trust the figures
MIN_THREADS = 2
MIN_OVERLAP = 0.20         # share of its windows in which 2+ threads sampled it
MIN_COST_RATIO = 1.5       # its mean cycles per drop / the calibrated uncontended cost
MIN_SHARE = 0.01           # estimated share of the threads' CPU time (below)

def is_finding(o: Sampled, base: Baseline, t: Thresholds = DEFAULT) -> bool:
    """True when the object's counter is fought over, not merely shared."""
    return (
        o.samples >= t.min_samples
        and o.threads >= t.min_threads
        and overlap(o) >= t.min_overlap                # overlap_windows / windows
        and cost_ratio(o, base) >= t.min_cost_ratio    # cycles / samples / base.uncontended
        and share(o, base) >= t.min_share              # est_ticks / base.cpu_ticks
    )
```

Addresses with no object to name are judged by the same five tests, so "passed the thresholds"
means the same thing for an object with a name and one without. A named object that passes the
first two and not all five is what the closing counts as "shared but uncontended".

**What the thresholds are set from** (*measured* on 2026-12-05, my Ryzen 9 8940HX under WSL2,
CPython 3.15.2, uncontended 23 or 24 ticks, Windows processor load 2 to 47%). The controls set
the floor and R1 sets the ceiling:

| Program, 16 threads unless stated | Objects sampled 200 times from 2 threads | Findings |
|---|---|---|
| R1 with a partial per thread | none | none, in 3 of 3 runs |
| `bench/local_compute.py`, arithmetic over each thread's own list | none | none, in 3 of 3 runs |
| The 26 `ftscalingbench` benchmarks that scale on 3.15.2 (6.2x to 8.4x; all but `deepcopy`) | none | none, in 3 of 3 runs |
| R1 shared, 2 threads | 3, every median drop at 1.0x, means 1.97x to 2.28x | 1, at least 19 to 23% of the CPU time |
| R1 shared, 4, 8 and 16 threads | 3, means 4x to 77x | 1, at least 26 to 38% |

Nothing in the controls is shared enough to judge, so the thresholds that separate the two
are the sample count and the thread count; overlap, cost and share stand guard over programs
that share an object without fighting over it. Two of them changed:

- **The cost test reads the mean drop, not the median.** At 2 threads R1 runs at a third of
  its one-thread rate, and still most of its drops cost what they cost alone: the contention
  is in the slow ones, so every median sits at one step of the counter. The mean, 45 to 61
  ticks against 23 (1.9x to 2.6x over 2026-12-04 and 05), sees it.
- **The bar is 1.5x, not 2.0x.** Here R1 at 2 threads averages 1.9x to 2.6x per object, and
  2.0x would still find it. The 4-core GitHub runner settled it: its uncontended drop is 56
  ticks, not 23, which squeezes every ratio, and at 2.0x R1 at 8 threads there, at least
  70% of the CPU time with 92% overlap, was no finding. At 1.5x it is found. The price, on
  that runner: R2 at 8 threads has up to eight findings whose drops average 1.5x to 1.7x (84
  to 95 ticks against 56), 2 to 6% of the CPU time each. Those drops do cost more than they
  would alone, so the findings are true if small, and R2 is not a control; missing R1 would
  not be. Here, R2 at 8 threads on 4 cores (`taskset -c 0-3`) has none, in 3 of 3. An object
  can also average 4x to 5x its uncontended cost when a few of its drops meet another thread
  (`ftscalingbench`'s `deepcopy` helpers do) and still be a small part of the time: the share
  test keeps those out, at 0.1 to 0.2%.

The sample, thread, overlap and share thresholds stay at 200, 2, 20% and 1%: no control came
near them, and R1 passes each by a wide margin at every thread count. R2 at its own speed
waits for locks and is M7's reproducer (section 9), so it is not a control. Read by the mean,
its objects' drops cost 7x to 14x the uncontended one at 16 threads on all 16 cores, and its
report there has none to four findings, 1 to 2% of the CPU time each: a real cost, small
beside its lock waits. `deepcopy` is not one either: it
scales 1.9x, and Stinter names why, the frozenset `copy._atomic_types` that every call checks
(at least 19% of the CPU time). That is R4's business (section 7.1).

The per-thread copies from section 4.1 fail the second and third tests: one thread each, no
overlap. The thresholds are written into every report, so a reader can see what was applied,
and M3's benchmark tests them again on programs nobody wrote for Stinter.

**A drop the scheduler interrupted is left out of the time.** The time stamp counter runs on
while a thread is off its processor, so a sampled drop that was preempted is timed with other
threads' slices in it. On the 4-core CI runner, R1 at 8 threads once read "at least 200% of
the threads' CPU time" that way. A sample longer than 50 µs (`collector::CEILING`) still counts
as a call from its thread, in its window and at its line, but adds only the timing's own ticks
to the sum and nothing to the mean. R1's mean drop at 16 threads is 1,408 to 1,477 ticks,
about 0.6 µs, so the ceiling is 80 times that; a preempted thread is off its processor for at
least the scheduler's base slice, 2.8 ms on this kernel (`/sys/kernel/debug/sched/base_slice_ns`,
Linux 6.18 under WSL2). *Measured* on 2026-12-05: R1 at 16
threads on 4 processors (`taskset -c 0-3`) had 10 such samples in a million, and its three
objects read 5 to 10% each. The snapshot counts them as `preempted`.

**The cost figure.** `est_ticks = (sum(sampled cycles) − samples × timer) × N`: an estimate of
the time stamp ticks all threads spent inside `_Py_DecRefShared` on this object, with the
calibrated cost of the timing itself taken back out of every sample so the figure never claims
more than was spent. `cpu_ticks` is the threads' total CPU time, from the process's CPU clock
(the sum of its threads' CPU clocks) between the tap's start and stop, turned into ticks with
the tick rate measured over the same span. The report calls `est_ticks / cpu_ticks`
"at least X% of the threads' CPU time", because it leaves out the inline increments and the
stalls the bouncing line causes in the caller. On the reproducer the hardware samples put 25% of
cross-core fills in `_Py_DecRefShared` and 63% in its caller, so the true cost can be several
times the lower bound. The real figure comes from `stinter try`.

**Related objects.** If hot object B is referred to by hot object A (found with
`gc.get_referrers(B)` at report time) and both are touched at a line in common, B is listed
under A instead of as its own finding: a partial's `func`, `args` and `keywords` are one
finding, not four.

The object that ties a group together need not be hot itself. *Measured* on 3.15.2: on the
reproducer the shared partial never passes through `_Py_DecRefShared` at all (the interpreter
loads the global without counting it); only its function, arguments and keywords do, about
equally. So an object that was not sampled also becomes the finding when two or more hot
objects it refers to are touched at a line in common, and they are listed under it. One hot
object under an unsampled one stays its own finding. Containers, namespaces, frames and classes
never tie a group together: they refer to nearly everything.

### 4.4 From an address to an object a person recognises

Two rules. **Never turn an address into a Python object unless Stinter holds a reference to
it:** addresses get reused once an object is freed. And **naming must not change how the
program runs:** the first design kept every hot object alive with one more reference, and
that reference alone made R2 run two thirds faster (section 9).

1. **Match at the end.** When the program has ended and sampling has stopped, Stinter lists
   every object the garbage collector tracks (`gc.get_objects()`, taken before anything else
   is built, so that nothing Stinter makes lands on a dead object's address) and compares each
   one's `id()` with the sampled addresses. What the collector doesn't track (strings,
   numbers, tuples of them) is reached from what refers to it. A match counts only when the
   object's type is the one every sample saw at that address. No address is followed: every
   object compared is one Stinter already holds a reference to. Nothing is done while the
   program runs, so the program runs as it would alone. Only addresses that passed
   `MIN_SAMPLES` with two or more threads are matched, the ones a report could show.
   *Measured* on a heap of a million tracked objects: 0.10 seconds for the comparison, and
   1.4 to 2.8 seconds more for the walk to untracked objects, which is made only when a hot
   address is still unmatched and held a type the collector may leave untracked. All of it
   comes after the program's last line.

   Two things this can't do. It can't name an object the program dropped before it ended. And
   it can't tell an object from an earlier one of the same type that lived at the same address
   and died during the run: that one's samples are counted with it. The lines in the report
   come from the samples, so they are right either way; the name, the holder and the look are
   those of the object alive at the end.
2. **Pin where it is harmless.** When an object passes `MIN_SAMPLES` with two or more threads,
   the collector puts its address on the hot list (at most 256 entries). The next sampled call
   on that object, which happens before the real decrement, so the object is certainly alive,
   looks at the object's shared count field. If a flag is set there, it adds one shared
   reference with the same atomic add `Py_INCREF` uses and records the pointer as pinned.
   The flags (maybe weakly referenced, queued, merged) only move forward while an object is
   alive, so a field with a flag set never reads zero again, and zero is the one value that
   changes what the interpreter does: its lock-free read gives up on a field that is exactly
   zero (`_Py_TryIncRefShared` in
   [pycore_object.h](https://github.com/python/cpython/blob/3.15/Include/internal/pycore_object.h)).
   A pin on a flagged object therefore changes no read, and a pin on an unflagged one would,
   so the unflagged one is left alone. A pinned object stays alive until the report is
   written, then is released: it is named even if the program drops it, and its address can't
   be reused from the pin on. Side effect: up to 256 objects live a little longer than they
   would have. `--no-pin` takes no reference at all.
3. **`--pin` pins every hot object,** flagged or not. It is for the program whose hot objects
   are built in a function, shared, and dropped before the end, so that the match finds
   nothing. The report then says it was made that way, because the program measured may not
   be the program as it runs alone.
4. **Identity at report time** (at exit, or on Ctrl+C, with sampling stopped), for each object
   matched or pinned, inside the target interpreter:
   - **Type**: `type(obj).__module__` and `__qualname__`.
   - **A short look**: `reprlib.repr` with a 60-character limit, so `(1,)` or `{}` reads as itself
     but no secret prints in full. `--no-repr` turns it off.
   - **Who holds it**: the module globals that refer to it (every module in `sys.modules`,
     checked with `is`); else the attributes of the classes modules define ("the class
     attribute `Config.CACHE`", with the line of the class body that binds it); else, one
     level down, the attribute of another hot object a global holds ("the attribute
     `SHARED.table`"), or an item of a list, tuple or dict a global holds ("the item
     `REGISTRY['main']`", in containers of up to 10,000 items). That gives "bound to the
     global `SHARED` in `partial_toy.py`". Each is a name `try` can reach the object by.
     A list, tuple or dict is named for its items when a module global holds it or it was
     handed to a thread whole (6.3): R3's threads fight over the three floats in
     `query_point`, and the finding is the list, with the floats as its items (`[0]`, `[1]`,
     `[2]`). Any other container is passed by, since containers refer to nearly everything.
     The garbage collector stops tracking a tuple that holds only numbers, so a global's
     container is looked into directly rather than found through the collector.
   - **Where it was created or bound**, cheapest first: for functions, classes and code objects,
     their own definition line; for an object held by a module global, the line in that module's
     code that stores the name (found by scanning the module's code objects for a
     `STORE_NAME` or `STORE_GLOBAL` of that name and reading its line from `co_positions()`);
     for objects handed to threads, the line of the `Thread(...)` or `executor.submit(...)` call
     that passed them in (section 6.3); otherwise "created at: not recorded; rerun with
     `--origins`". The line that binds a global counts only for the object the global
     holds: for an attribute or item under it, the line binds the global, not the object.
5. **`--origins`**: a second run with `tracemalloc` started at interpreter startup, one frame
   deep, matching objects by type and holder to the first run's findings, then
   `tracemalloc.get_object_traceback(obj)` for the creation line. A separate run, because
   `tracemalloc` takes a lock on every allocation while it is on and would distort the
   contention being measured. The second run's output is discarded and it is not measured.
   Only an object a name holds can be found again in another process; for any other the
   line says so. An object whose memory came from a free list filled before tracing began
   has no traceback (*measured* on 3.14.10 and 3.15.2: a list literal at module level), so
   it gets no line rather than a wrong one.
6. **The lines that touch it.** Each sample carries a code object's address and the offset of
   the instruction that was running. Code objects are long-lived and use deferred reference
   counting; at report time the address is matched by `id()` against the code objects in
   `gc.get_objects()` (the free-threaded collector tracks them all), then the offset becomes a
   line, and the expression on it, through `co_positions()`. The caller address becomes a C
   function name from the symbol table of the file it was loaded from, so the report can say
   "inside C: `partial_vectorcall`", which is how a person tells their own code from the
   interpreter's.
7. **Objects with nothing left to name**: reported by type alone, with their lines, under
   "short-lived objects", never as a finding with a name. The type is found the same way as a
   code object, by matching the sampled type address against the `id()` of live types. An
   address whose samples saw two different types was freed and reused during the run; it is
   listed without a type, and no object at it is trusted to speak for the samples.

### 4.5 The hardware cross-check (M5)

On bare-metal Linux with IBS (AMD Zen 4 and later) or PEBS (Intel), `stinter verify` runs the
program under `perf c2c record -a` while the tap runs with `--snapshot`, which also writes a heap
map at exit: the address, size and type of every object `gc.get_objects()` returns plus every
pinned object. `perf c2c report` gives the contended cache lines and the data addresses within
them; each address is matched to the object whose memory contains it, and the offset says what
was hit, from the free-threaded object header
([object.h](https://github.com/python/cpython/blob/3.15/Include/object.h)):

```c
struct _object {                 // free-threaded build, 64-bit
    uintptr_t ob_tid;            // offset  0: owning thread
    uint16_t ob_flags;           // offset  8
    PyMutex ob_mutex;            // offset 10: the per-object lock
    uint8_t ob_gc_bits;          // offset 11
    uint32_t ob_ref_local;       // offset 12: the owner's count
    Py_ssize_t ob_ref_shared;    // offset 16: the shared count, the one that bounces
    PyTypeObject *ob_type;       // offset 24
};
```

A write at offset 16 is reference-count contention; at offset 10, lock contention; past the
header, sharing of the object's own data, or false sharing with a neighbour. *Measured*: 3.15.2's
`_Py_DecRefShared` begins `mov 0x10(%rdi),%rax`, a load from offset 16, which matches. The check:
of the hardware's top 10 contended objects on each reproducer, at least 9 are among Stinter's
findings.

---

## 5. Architecture

Pattern: **a pipeline with a native producer and a Python consumer.** The part that runs inside
every thread is native and does as little as possible; everything that needs judgment or Python
objects runs once, at the end, in Python.

```text
 stinter run -- python3.15t app.py          (python3.15t -m stinter, in the target environment)
        |
        |  starts the tap, then runs the program in the same process
        v  as a fresh __main__
 +---------------------------------------------------------------------------+
 | target process                                                            |
 |                                                                           |
 |  worker threads ---- Py_DECREF on a non-owned object                      |
 |        |                    |                                            |
 |        |              _Py_DecRefShared  (entry patched)                   |
 |        |                    |  1 in N                                     |
 |        |              stinter_sample ---> ring buffer (one per thread)    |
 |        |                                         |                       |
 |        |                         collector thread (Rust, no Python)       |
 |        |                         per-object tables, hot list, pins        |
 |        |                                         |                       |
 |  at exit / Ctrl+C:  resolver (Python) <----------+                       |
 |                     types, holders, lines, C callers, findings           |
 +---------------------------------------------------------------------------+
        |
        v
   report.json  -->  stinter report (text)      stinter try / curve (reruns)
                                                stinter verify (perf c2c, M5)
```

```text
stinter/
  Cargo.toml        the Rust workspace: crate versions and lints
  pyproject.toml    the wheel: maturin builds rust/tap into python/stinter as stinter._tap
  rust/tap/src/
    lib.rs        the PyO3 module stinter._tap: start(), stop(), snapshot()
    symbols.rs    finding exported interpreter functions, reading their first bytes,
                  naming the function an address is in
    patch/        decode and relocate (x86_64.rs, aarch64.rs), write the jump (install.rs)
    hook.rs       the fast path and the sampled path
    ring.rs       per-thread ring buffers
    hot.rs        the hot list: addresses waiting to be pinned, and the pinned ones
    tap.rs        starting and stopping: checks, patch, the collector thread
    collector.rs  per-object tables, windows, which addresses have become hot
    offsets.rs    reading _Py_DebugOffsets from the running interpreter
    calibrate.rs  the uncontended cost
  python/stinter/
    __main__.py     the command line
    _boot.py        loads the tap, records thread hand-offs, runs the program in-process
    interpreter.py  which interpreters are supported, and what the rest are told
    doctor.py       the doctor's report and verdict
    resolve.py      addresses to objects (matched at the end, or pinned), holders, lines
    findings.py     thresholds, grouping, the cost figure
    fixes.py        the fix catalogue (section 6.4)
    report.py       the text report
    document.py     the saved report (stinter.report/1): writing it, reading it back,
                    and the report command
    curve.py        running a command at 1, 2, 4, 8, 16 threads
    try_.py         the immortal experiment
    verify.py       perf c2c and the heap map (M5)
  bench/          reproducers, controls, library hunts, results
    _harness.py     starts the threads together, counts calls, prints the rate line
    r1_partial.py   R1 and its per-thread control
    r2_modern_di.py R2 and its isolated control
  tests/
```

This is the planned layout; [ROADMAP.md](ROADMAP.md) says which parts exist.

**Dependency rule:** the Rust tap knows nothing about reports; the Python side never runs on the
hot path. `_boot.py` is the only module that imports the tap. The PyO3 binding in `lib.rs` sits
behind the crate's `extension` feature, which only the wheel build turns on, so everything else in
the tap compiles and runs its tests with no Python present.

**One run, end to end.** `stinter run -- python3.15t app.py args` checks the interpreter, then
works out what that command would have this interpreter run (a script, `-m module` or
`-c code`) and runs it in the same process. No second interpreter is started: Stinter is
already running inside the one the tap was built for, and the program's objects have to be in
reach when the report is written. `_boot` starts the tap, which calibrates, patches
`_Py_DecRefShared` and starts the collector; wraps `threading.Thread.start` and
`concurrent.futures.Executor.submit` to record hand-offs; and runs the program as a fresh
`__main__` module with its own `sys.argv` and `sys.path[0]`, then waits for its threads as the
interpreter would. It compiles and executes the program itself, not through `runpy`, because
`runpy.run_path` puts `sys.modules` back as it was when the program ends
([runpy](https://docs.python.org/3.15/library/runpy.html#runpy.run_path)), and the program's
module, still in `sys.modules`, is how a finding gets its name. The program has to meet the
interpreter it would have met under `python`, so `_boot` compiles it from a syntax tree: on a
free-threaded build, `compile()` of source text keeps the code's constants mortal, where the
interpreter's own compile of a script makes them immortal
([bltinmodule.c](https://github.com/python/cpython/blob/v3.14.10/Python/bltinmodule.c#L875-L887),
[codeobject.c](https://github.com/python/cpython/blob/v3.14.10/Objects/codeobject.c#L142-L147)).
*Measured* on 3.14.10, before that was found: `ftscalingbench`'s `mult_constant` ran six times
slower on 16 threads than on one under Stinter, against seven times faster without it, and the
report named its constant `1.01`. The program's `__main__` also gets the `builtins` module as
its `__builtins__`, not the module's dict. Worker threads sample as they go. When the program ends (it returns, calls
`sys.exit`, raises, or is stopped with Ctrl+C), the tap stops sampling, drains the rings, and
hands the tables to `resolve.py`; the text report is printed after the program's own output,
the same report is saved as JSON when `--out FILE` names a file, and Stinter exits with the
program's exit status. Nothing is written unless `--out` asks for it: the first design left a
`stinter-<pid>.json` behind after every run, one more thing to clean up after a tool that is
run many times in a row.

---

## 6. Core systems

### 6.1 Command line

```text
python3.15t -m stinter run [--rate 64] [--out FILE] [--all] [--pin | --no-pin] [--no-repr]
                           [--origins] [--min-share 0.01] [--dry-run] -- <command…>
python3.15t -m stinter report FILE.json [--all] [--json]
python3.15t -m stinter try --immortal MODULE:NAME[.ATTR…] [--only] [--threads 1,2,4,8,16]
                           [--repeat 5] [--rate REGEX] -- <command with {threads}>
python3.15t -m stinter curve [--threads 1,2,4,8,16] [--repeat 5] [--rate REGEX]
                             -- <command with {threads}>
python3.15t -m stinter verify -- <command…>          (M5: bare-metal Linux, root)
python3.15t -m stinter doctor                        interpreter, build, patchability, counters
```

`<command…>` must start the same interpreter (`python3.15t …`, or a script whose shebang is
it); `stinter run` refuses a different one, since the tap can only load into the interpreter it
was built for.

**Measuring throughput (`curve`, `try`).** `{threads}` in the command is replaced by each count.
By default the program is assumed to do a fixed amount of work, and speedup is time at 1 thread
over time at N. With `--rate REGEX`, Stinter takes the number the regex captures from the
program's last matching output line (for example `calls/s=([\d.]+)M`) and reports that instead.
Each point is the median of `--repeat` runs (default 5), after one discarded warm-up run.

### 6.2 The report

Text, printed at the end of `run` and by `report`. The exact wording for one finding
(the numbers are illustrative, shaped like the reproducer's):

```text
Stinter 0.1 · python 3.15.2 free-threaded · 16 threads · 12.4 s · 1 in 64 shared decrements sampled

Finding 1 of 1: reference-count contention
  Object      functools.partial  functools.partial(<function f>, 1)
  Held by     the global SHARED in partial_toy.py, set at line 19
  Shared by   16 threads, two or more of them at once in 99% of 10 ms windows
  Cost        at least 25% of the threads' CPU time goes to dropping references to it
              (412 ticks per drop on average; 21 when uncontended on this machine)
  Touched at  partial_toy.py:30   fn(2)   16 threads   100% of samples   inside C: partial_vectorcall
  Also hot    its .args (tuple (1,)), .func (function f), .keywords (dict {}): same lines

  Why   Threads that don't own them take and drop references to this object's fields at
        the line above, so all 16 threads write the same counters.
  Fix   Give each thread its own: create the functools.partial inside the thread
        function, or pass a fresh one to each thread.
  Or    Keep one, and hand each thread a ft_utils.local.LocalWrapper(SHARED).
  Note  The references are taken inside C (partial_vectorcall), not by your Python code.
        If that function is CPython's and a copy per thread isn't possible, this is
        worth reporting to CPython.
  Test  python3.15t -m stinter try --immortal partial_toy:SHARED -- python3.15t partial_toy.py shared 2 {threads}

Nothing else passed the thresholds. 3 shared but uncontended objects and 2 short-lived
objects are listed with --all. Samples dropped: 0. Thresholds: 200 samples, 2 threads,
20% overlap, 1.5x uncontended cost, 1% of CPU time. Some builds of Python drop part of
their shared references where Stinter can't see them; `python -m stinter doctor` checks
this one.
```

When nothing passes: "No reference-count contention found. If the program still doesn't scale,
look at lock waits (samply shows time in `_PyMutex_LockTimed` and `_PyCriticalSection_BeginSlow`)
and at work that isn't parallel." A tool that says "nothing here" plainly is as useful as one
that finds something.

**Every report ends with what it can't show.** The last sentence says that some builds of Python
drop part of their shared references where Stinter can't see them, and that `doctor` checks this
one (section 9). It is the same in every report: `run` doesn't read the interpreter's file, and
on 3.14.10 a report that finds nothing would mislead without it.

**The wording follows what was measured.** "Why" says threads, not cores, because threads are
what the tap counts; it says "this object's fields" when the samples were of the fields and
"this object" when they were of the object. "Touched at" ends with who dropped the reference:
`inside C: name` for a C function, or `bytecode: OPERATION` when it was the interpreter's own
handler for one of the program's bytecode operations (they appear in the symbol table as
`_TAIL_CALL_<OPERATION>`), in which case there is no Note, since no C function is at fault. When
objects passed the thresholds but none was left to name, the report says "No finding has a
name: 2 objects passed the thresholds but didn't outlive the run, so nothing was left to name",
gives the busiest one's type and line, and ends "--pin keeps such objects alive to be named, and
can change how the program runs." It never says "nothing found". A report made with `--pin`
says so in its closing: "Hot objects were pinned (--pin), which can change how the program
runs."

**The share is rounded down,** to a whole percent from 10% up and to a tenth below, because
the line says "at least".

**`--all` lists what the closing only counts.** After the findings come the shared but
uncontended objects, each with the lines a finding has and, where a finding has its advice,
the thresholds it fell short of; then the short-lived objects, each by the type its samples
saw:

```text
Shared but uncontended 2 of 18
  Object      modern_di.scope.Scope  <Scope.APP: 1>
  Held by     no module global
  Shared by   16 threads, two or more of them at once in 100% of 10 ms windows
  Cost        at least 0.8% of the threads' CPU time goes to dropping references to it
              (24 ticks per drop on average; 24 when uncontended on this machine)
  Touched at  resolver_compiler.py:321   container.scope == scope   16 threads   100% of samples   bytecode: COMPARE_OP
  Short of    1.5x uncontended cost, 1% of CPU time

Short-lived 1 of 2
  Object      dict, gone before the program ended
  Shared by   4 threads, two or more of them at once in 90% of 10 ms windows
  Cost        at least 4% of the threads' CPU time goes to dropping references to it
              (400 ticks per drop on average; 21 when uncontended on this machine)
  Touched at  server.py:41   handle(request)   4 threads   100% of samples   bytecode: CALL
```

The closing then says they "are listed above". `run` takes `--all` as well as `report`, so
"listed with --all" is true whether or not the run saved a file. A group with nothing in it
is left out of the count ("3 shared but uncontended objects are listed with --all"), and the
count is given when there is no finding too: a program that doesn't scale and has no finding
is when a reader most wants to see what was shared.

**The Test line** is printed for a finding a module global holds, since that is how `try`
reaches an object. It is the command as it was run, with two changes. The module is named the
way `try` reads it: the program's own file by its name without `.py`. And the one argument
equal to the number of threads sharing the object becomes `{threads}`; when no argument is, or
two are, the command is printed as it was run, followed by "(with {threads} where the thread
count goes)". It stays on one line however long, because it is there to be copied. Stinter
can't know how a program reports its throughput, so the line has no `--rate`: a program that
runs for a set time and prints a rate needs one added, and `try` says so when it measures
wall time.

**The JSON** (`stinter.report/1`), which `run --out FILE` writes, holds the run facts, the
calibration, the thresholds, and per object: address, type, repr, holders, origin, threads,
samples, overlap, cycles, cost share, lines (file, line, function, C caller, threads, share),
related objects, fix ids, and the `try` command. It is versioned; fields are only added
within `/1`.

- The run facts say where and when the numbers were taken: Stinter's and the interpreter's
  versions, the command, the start time in UTC, the kernel (which names WSL2), the
  architecture and the processor count.
- The objects are in three lists, `findings`, `uncontended` and `short_lived`, with the same
  keys in each; a short-lived object has nulls and empty lists where only a live object
  could fill them in.
- An address is a string in hexadecimal, because it is wider than the 53 bits a JSON number
  keeps whole in most readers.
- `origin` is the line that binds the global holding the object, or, for an object no global
  holds, the line that handed it to threads (`"how": "handed"`). `handed` lists every such
  line, with what the argument was called and the call as written. With `--origins`, or for
  a function, class or code object, `created` holds the creation line (`"how"`: `"traced"`
  or `"defined"`), and the origin is that line. `role` says what kind of object it is where
  that changes the fix (a class, function, module or code object, or one a compiled
  extension made, with `extension` naming the module), and each holder has a `kind`
  (`global`, `class attribute`, `attribute`, `item`). The run facts say whether `--origins`
  ran.
- `stinter report FILE` writes the text from the file's values and judges nothing again, so
  it prints what the run printed, and a finding stays one under whatever thresholds a later
  version applies. The figures that can be worked out from the rest (overlap, cost ratio,
  cost share, each line's share) are there for other programs and are not read back.
  `--json` prints the document itself, whole, keys a later version added included.

### 6.3 Thread hand-offs

While `stinter run` runs the program, `handoff.Recorder` wraps `threading.Thread.__init__`
and `ThreadPoolExecutor.submit` (and so `map`, which calls it). `__init__` rather than
`start`, because the constructor is the line where the arguments are written. Each call
records its place in the source (file, line and columns) and the `id()` and type of every
argument, and of the items of any list, tuple or dict argument of at most 64 items, one
level deep; a bigger container is recorded as itself, since listing ten million points at a
thread start would cost more than the thread. Only numbers are kept, never a reference, so
nothing lives longer than it would have. The pool's own worker threads, which `submit`
starts with the pool's plumbing as their arguments, are not recorded. Wrapping is in Python,
at thread creation only: rare, cheap, and off the hot path.

At report time an object matches a record when its `id()` and its type's are the ones
recorded (with the caveat of a match at the end, 4.4), and what it was called is read from
the call's source with `ast`: "Handed to threads at nn.py:41 as query_point:
threading.Thread(target=find_closest_worker, args=(points, …))". That is the "line that
shares it" for objects passed in rather than held in a global. An argument the source
doesn't spell out (`*args`, a tuple built elsewhere, the iterables of `map`) is given by its
line alone.

### 6.4 The fix catalogue

The report chooses fixes from the object's kind and how it is held. Each fix states when it
applies; none is offered where it can't work.

| Situation | Fix offered | Source |
|---|---|---|
| A read-only object of any kind, passed to or reached by each thread (lists, dicts, tuples, partials, instances) | **A copy per thread**: create it inside the thread function, slice it (`points[start:end]`), or `copy.copy` it once per thread. | Forum thread: Pitrou and Benjamin's advice, and the per-thread copy that scaled 8.8x in section 4.1 |
| A list, tuple or dict whose items the threads fight over (the samples are of its items, not of it) | **A copy per thread with items of its own**: for floats or integers, `array.array("d", query_point)` (or `"q"`) inside the thread function, since reading an array makes a new object owned by the reader; otherwise a copy made with new items. A plain copy (`query_point[:]`) holds the same items, and a thread-local handle would still count them, so neither is offered. | R3, measured (7.1) |
| The object must stay shared, or is mutable shared state | **A thread-local handle**: `ft_utils.local.LocalWrapper(obj)` or `cereggii.ThreadHandle(obj)`, created once per thread. The wrapped object's count changes only when the handle is made or destroyed. | [ft_utils local API](https://facebookincubator.github.io/ft_utils/local_api.html), [cereggii](https://github.com/dpdani/cereggii) |
| A `str` built at run time and used as a shared key or attribute name | **`sys.intern()`**: in the free-threaded build interned strings are immortal. | [Free-threading howto, 3.14](https://docs.python.org/3.14/howto/free-threading-python.html) |
| An object created in a C extension (type, capsule, singleton, cache) | **Make it immortal at creation**: `PyUnstable_SetImmortal(obj)` (3.15; the object must be uniquely referenced at the call, so right after creation; on 3.14 through pythoncapi-compat, as NumPy does). | [C API, 3.15](https://docs.python.org/3.15/c-api/object.html), [Quansight](https://labs.quansight.org/blog/scaling-numpy-on-free-threaded-python) |
| A garbage-collected object created in a C extension and reached from many threads | **Deferred reference counting**: `PyUnstable_Object_EnableDeferredRefcount(obj)` (3.14), soon after creation, for example in `tp_new`. | [C API, 3.15](https://docs.python.org/3.15/c-api/object.html) |
| References taken and dropped by C code on every call (the "inside C" line names a C function) | **Use a borrowed reference in the hot path**, if that function is yours; if it is CPython's, report it upstream with the Stinter output. | CPython issue 159157 |
| Before 3.15: a descriptor a class holds (a `staticmethod`, `classmethod`, `property` or a descriptor of the program's) | **Run it on CPython 3.15**, which gives every function and descriptor in a class body deferred reference counting when the class is made; on 3.14, where the code allows it, look the attribute up once, outside the loop. | [typeobject.c, v3.15.2](https://github.com/python/cpython/blob/v3.15.2/Objects/typeobject.c#L4911-L4919); `ftscalingbench`'s `descriptor`, measured (7.1) |
| Before 3.15: any other value a class holds, read through the class (an enum member, a class-level constant) | **Read it once into a local**, outside the loop (`red = Color.RED`): 3.14 leaves the read a plain `LOAD_ATTR` that counts the reference when the value isn't deferred, and using a local counts nothing. Or run it on 3.15, which specialises the read, enum members included. | [specialize.c, v3.14.10](https://github.com/python/cpython/blob/v3.14.10/Python/specialize.c#L1557-L1566) and [v3.15.2](https://github.com/python/cpython/blob/v3.15.2/Python/specialize.c#L1212-L1240); 16 threads reading `Color.RED` 3 million times each took 5.08 s, and 0.07 s with the read hoisted (3.14.10, WSL2, 2026-12-05) |
| A function, class, module or code object, or a built-in function | Rarely a finding: CPython already uses deferred reference counting for these, so references from Python frames are not counted. If one shows up, the "inside C" line says which C code took the references; treat as the row above. | [Free-threading howto, 3.15](https://docs.python.org/3.15/howto/free-threading-python.html) |

The first row that applies is the one offered, except that the two class rows come before
the others whatever else of the object is hot: a staticmethod's `__func__` being hot doesn't
make it something a thread can copy. They apply only on an interpreter before 3.15, decided
where the object is resolved; on 3.15 those reads write no count, so what remains is C code's,
the "inside C" row. An object counts as made in a C extension when
its type's module was loaded from a compiled file outside the standard library's own folder;
whether the garbage collector tracks objects of its type picks between immortal at creation and
deferred reference counting. Those two rows are the extension author's to apply, so they start
"If you maintain ..." and keep the thread-local handle as what the program itself can do. The
string row applies to a `str` whose own count was fought over, not to strings among a
container's items, which the container's row covers.

**No fix is offered from Python code to make an object immortal.** It can only be done through
CPython's internals, it leaks the object, and it is what `try` uses for an experiment, nothing
more. modern-di issue 435 closed for exactly this reason. The report says so if asked.

### 6.5 The immortal experiment (`try`)

```text
python3.15t -m stinter try --immortal partial_toy:SHARED --rate 'calls/s=([\d.]+)M' -- python3.15t partial_toy.py shared 2 {threads}
```

1. **Finds what is hot with the object.** Runs the program once under the sampler, in the same
   process, at the largest thread count, and reads off the attributes of the named object that
   the report would list under it as "also hot" (for the partial: `.args`, `.func`,
   `.keywords`). They are made immortal with it; on R1 they are the whole finding, since the
   partial itself never passes through the sampled path. `--only` skips this run and makes only
   the named object immortal.
2. **Runs the command at each thread count twice,** as `curve` does: as it is, and with the
   objects made immortal. Both go through the same loader (`python -m stinter.try_`, which runs
   the program inside the interpreter the way `stinter run` does), so the one difference
   between the two columns is the immortal objects.
3. **The moment** is the program's first `threading.Thread.start`, which thread pools go
   through too: by then module globals exist and no worker has touched them. The target is
   found by name: the program's own file answers to its name without `.py` (it runs as
   `__main__`), any other module is looked up in `sys.modules`, then attribute by attribute.
4. **Immortalizes each** with CPython's internal `_Py_SetImmortal`, found with `dlsym` (exported
   in 3.14.10 and 3.15.2, *measured*). `PyUnstable_SetImmortal` can't be used: it refuses an
   object that isn't uniquely referenced, and a global never is. A `str` is refused: strings
   become immortal through `sys.intern()`, which is also their fix (section 6.4).
5. **Prints both curves and the ratio** at each count, a row as each count finishes.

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

(*Measured* on R1 on 2026-12-04, CPython 3.15.2, in millions of calls a second;
[bench/results](bench/results/2026-12-04.md) has the run.) Without `--rate` the two columns are
seconds of wall time and the gain is before over immortal; for a program that runs for a set
time and prints its rate that says nothing, and `try` says to add `--rate`.

When the object can't be reached from a module global, `try` says so before it prints a row:
the module isn't loaded, it has no such global, or an attribute can't be read. For
objects no global holds, such as a list created per request and handed to threads, it suggests
applying the per-thread-copy fix and comparing the two programs with `curve`. If the program
never starts a thread, or the interpreter doesn't export `_Py_SetImmortal`, nothing is made
immortal and the run fails with that reason, never with a curve that looks like a result.

### 6.6 Supported internals and how they are found

| What | How it is found | Checked against |
|---|---|---|
| `_Py_DecRefShared` | `dlsym(RTLD_DEFAULT)`; exported | 3.14.10, 3.15.2 |
| `_Py_SetImmortal` | `dlsym`; exported, internal | 3.14.10, 3.15.2 |
| `PyThreadState_GetUnchecked` | public C API since 3.13 | 3.14.10, 3.15.2 |
| Frame layout: `current_frame`, `previous`, `f_executable`, `instr_ptr`, `tlbc_index`; the code object's `co_tlbc` | `_PyRuntime.debug_offsets`, which starts with a cookie and version the tap checks | 3.14 and 3.15 headers; running 3.14.10 and 3.15.2 |
| A code object's type | `dlsym("PyCode_Type")`; public | 3.14.10, 3.15.2 |
| Object header: `ob_type` at 24, `ob_ref_shared` at 16 | the free-threaded `struct _object`; at startup the tap checks `ob_type` against the debug offsets, and adds one reference to a fresh object at offset 16 to see that the interpreter counts it | 3.15 `object.h`; 3.15.2 disassembly |
| `_Py_DecRefShared`'s first instructions | decoded at startup; patching refuses if they include anything the relocator doesn't handle (an indirect jump, a return), and `doctor` explains | 3.15.2: `mov`, `lea`, `cmp`, `setb`, `jb` to `.cold`; on aarch64 (3.14.10, 3.15.2) `stp x29, x30, [sp, #-64]!`, which names no address |

### 6.7 Safety inside someone else's program

- **Refusal over risk.** If anything in 6.6 doesn't match, the tap doesn't patch, prints why, and
  the program runs unprofiled.
- **The patch is written with every other thread stopped.** The tap patches during `_boot`,
  before the program's own code starts threads; `doctor` reports any thread already running
  (from a `sitecustomize`, say) and the tap then refuses.
- **Re-entrancy**: a thread-local "in sample" flag; nested calls take the fast path.
- **Fork**: after `os.fork()` the child turns sampling off (a `pthread_atfork` handler) and
  writes nothing.
- **Thread exit**: a thread-local destructor flushes the ring and marks it free for reuse.
- **Code pages are restored** to read-and-execute; the tap never leaves memory writable and
  executable at once. On systems that forbid changing code pages (strict SELinux policies),
  `doctor` says so. Such a rule bites on the way back: the page can be made writable and
  written, and is then refused when it asks to be executable again, which would leave the
  interpreter with a page of code it can't run. So before the patch, and in `doctor`, the tap
  does the same three steps to a second, private mapping of that page of the interpreter's
  file, which nothing executes, and refuses if any step fails or the file can't be opened and
  mapped again to try them. It is tested against the
  kernel's own switch for this, `PR_SET_MDWE`
  ([prctl(2)](https://man7.org/linux/man-pages/man2/PR_SET_MDWE.2const.html), Linux 6.3),
  turned on in a child process.
- **`doctor` and `run --dry-run` write nothing.** Both have the tap do everything it does
  before patching: count the threads, find the internals, build the page the jump would lead
  to, time an uncontended decrement through the untouched function. The page is then
  unmapped, and the jump is printed instead of written. Both also read the interpreter's
  file for copies of the decrement outside the hooked function (section 9); that only reads.
  `run --dry-run` also checks the command, and doesn't start it.
- **Nothing leaves the machine.** No telemetry. The report holds `repr` snippets of the
  program's objects; `--no-repr` drops them.

### 6.8 Testing

- **Rust:** relocation tests that patch a copy of each supported interpreter's
  `_Py_DecRefShared` bytes and compare the trampoline's behaviour with the original on a
  simulated object; ring-buffer tests under many threads; the collector's window arithmetic.
- **Python:** finding thresholds and grouping as table tests; resolution of holders, origins
  and lines on small programs with known answers.
- **End to end:** the benchmark (section 7) is the acceptance test. CI runs a 2-second version
  of R1 and the controls on every push, on x86-64 and aarch64, with 3.14t and 3.15t.

---

## 7. The benchmark and the numbers

### 7.1 Programs

**Reproducers** (each has a known cause, so they test G1; R2's is lock waits, which M7
measures):

| Id | Program | Known contended object | Fix to apply |
|---|---|---|---|
| R1 | One shared `functools.partial` called in a loop (CPython [159157](https://github.com/python/cpython/issues/159157)), 3.15 | the partial, its `args`, `keywords`, `func` | a partial per thread over its own copy of `f` |
| R2 | modern-di resolving one singleton from N threads ([435](https://github.com/modern-python/modern-di/issues/435)), pinned at the release current on 2026-08-30 | none among its reference counts: at its own speed the threads wait on the locks that failed lock-free slot reads fall back to (section 9). It is M7's lock-wait reproducer; until M7 its report has no finding, or a few small ones, 1 to 6% of the CPU time each | resolve once per thread, or a `LocalWrapper` |
| R3 | Nearest neighbour over 10 million 3-D points ([forum](https://discuss.python.org/t/slower-performance-with-disable-gil-on-threaded-nearest-neighbor-benchmark-10m-points/95365), [code](https://github.com/basileMarchand/benchmark_python3.14_nogil)), time measured with `perf_counter`; `bench/r3_nearest.py` is my own version of it, the same search over the same shapes of data | `query_point`'s three floats, read by every thread on every step: a reference-count finding. And `points`, whose items' reads fall back to its lock: a lock wait, M7's like R2's (section 9) | a copy of the query point with floats of its own in each thread (`own-query`), and a slice of the points made by each thread for itself (`own-all`) |
| R4 | The `ftscalingbench` benchmarks that report "slower" on 3.15.2 at 16 threads | whatever Stinter finds; each finding is checked by the immortal experiment | per finding |

**Controls** (the right answer is no finding, so they test G2): R1 with a partial per thread;
a pure-computation loop over thread-local data (`bench/local_compute.py`); CPython's
`ftscalingbench` benchmarks that scale on the interpreter at hand; and R1 under the GIL build,
where `run` must refuse. On 3.15.2 at 16 threads every benchmark but `deepcopy` scales (6.2x to
8.4x, median of 5 runs on 2026-12-05); on 3.14.10, every one but `deepcopy`, `descriptor`,
`enum_attr` and the two namedtuple benchmarks (6.9x to 9.3x; those five run 0.1x to 0.5x).
R1's own per-thread fix reaches 7.7x on the same machine, so 8x, the bar first planned, is
above what this machine gives anything. The benchmarks that don't scale are findings, and R4's. `ftscalingbench` is copied as published at
tag `v3.15.2` into `bench/vendor/`.

**Libraries to hunt in.** These are candidates, not claims: each has free-threaded wheels for
3.14 and 3.15 on PyPI (checked 2026-12-02), and each is normally used with one long-lived object
shared by every request thread, which is the pattern that contends.

| Library | Version checked | The shared object, and the benchmark |
|---|---|---|
| **pydantic-core** (through pydantic) | 2.50.5 | One model's validator, shared by every thread of a web server. Benchmark: validate 100,000 nested JSON payloads with one `TypeAdapter`, split across a thread pool. |
| **msgspec** | 0.23.0 | One `msgspec.json.Decoder` for a message type, created once and reused for every message. Benchmark: decode 100,000 messages into `Struct` types across a thread pool. |
| **Jinja2** (with MarkupSafe 3.0.4) | 3.1.6 | One `Environment` and compiled `Template`, shared by all request threads. Benchmark: render one page template 100,000 times across a thread pool. |

### 7.2 Metric and targets

- **The number:** operations per second at 1, 2, 4, 8 and 16 threads, before and after each fix,
  as the median of 5 runs after a warm-up, on my Ryzen 9 8940HX under WSL2 (stated with every
  chart, with the CPython version). Bare-metal figures are added in M5.
- **Overhead target (G3):** with Stinter attached at the default rate, at most 5% fewer
  operations per second at 16 threads on R1, R2 and R3 (M0 accepts 10%).
- **False findings (G2):** zero on every control. On R1 and R3, the first finding is the known
  object (2 of 2). R2 is not counted here: its cause is lock waits, and until M7 measures
  them its report has no finding, or a few at the edge of the thresholds. Every finding on R4 must raise throughput by at least 10% when its object is
  made immortal, or it counts as a false finding; target zero.
- **Hardware agreement (M5):** at least 9 of the hardware's top 10 contended objects on each
  reproducer are among Stinter's findings.
- **Receipts (G6):** at least one fix found by Stinter merged upstream in one of the three
  libraries or in CPython, with its before and after curves.

---

## 8. Milestones

Each runs on its own and ends in a number. Counts are budgets; a milestone that grows gets
split.

- **M0: The first result (R1 and R2, end to end).** Six steps, with step 3 done by the tap,
  since `perf c2c` doesn't work in WSL2:
  1. Put R1 and R2 in `bench/`.
  2. `stinter curve` runs each at 1, 2, 4, 8 and 16 threads: the before curves.
  3. The tap: patch `_Py_DecRefShared` on Linux x86-64, sample 1 in 64 with object, type,
     thread, frame and caller, drain to per-object tables.
  4. Pinning and resolution: type, holder, the lines that touch it, the C caller.
  5. The text report in section 6.2's wording.
  6. `stinter try --immortal`, then apply the real fix, rerun the curves and publish both.
  **Number:** R1 at 16 threads, before and after (0.17x and about 8.8x on my machine on
  2026-12-02; 0.10x and 7.72x when M0 was measured on 2026-12-04,
  [bench/results](bench/results/README.md)), with the report naming `SHARED` first. **Test:** the report's first finding on R1 is the partial bound
  to `SHARED`, with the line of the call in the worker loop and `partial_vectorcall`; on R2, the
  singleton is named, listed under the cache entry that holds it (*measured* on 3.15.2: both
  are sampled from 15 of the 16 threads, all but the one that owns them, and section 4.3 lists
  a hot object under the hot object that refers to it); the per-thread-copy control has no
  finding; overhead at most 10%. The R2 part held only in the program the pin made: at its
  own speed R2 waits for locks (section 9), so it has left the reference-count Tests and is
  M7's reproducer.
- **M1: Contention, not sharing.** Four steps in [ROADMAP.md](ROADMAP.md): the calibration and
  the cost figure, the JSON report, the controls and the thresholds set from them, and naming
  without changing the program. Calibration, windows, the five thresholds set from the
  benchmark, the cost lower bound, the JSON report, drop counting, overhead under 5% in
  either direction (the pin must not speed the program up either; section 9). The thresholds,
  and the figure the cost test reads, are set from R1, its per-thread control and the
  `ftscalingbench` controls; R2 is not something they have to catch.
  **Number:** false findings on all controls (target 0) and overhead at 16 threads on R1 to R3.
- **M2: Names and origins.** Holders through module globals and attributes, binding lines from
  `co_positions()`, thread hand-offs (6.3), `--origins`, related-object grouping, the fix
  catalogue. **Number:** on R3, the report names `query_point` with the line that hands it to
  threads, and the suggested fix, applied with the slice per thread that `points` needs (a lock
  wait, section 9), scales R3 to at least 4x at 8 threads.
- **M3: The benchmark and the hunt.** R4 over all of `ftscalingbench`, the three libraries'
  benchmarks, curves as SVG, a results page in the repository. Issues or pull requests to each
  library where Stinter finds something. **Number:** findings per library, each with its
  immortal-experiment gain; at least one upstream pull request.
- **M4: aarch64 and the first release.** The aarch64 patcher, CI on `ubuntu-24.04-arm`, wheels for
  3.14t and 3.15t on both architectures, `doctor`, `stinter 0.1` on PyPI. **Number:** R1 to R3
  results identical in findings on x86-64 and aarch64. (Measured on 2-CPU runners: identical
  for R1 on 3.15 and the controls, not shown for R2 and R3; section 9.)
- **M5: Hardware ground truth.** `stinter verify` with `perf c2c` and the heap map, run on this
  laptop booted into Linux from a USB drive (IBS on Zen 4). **Number:** agreement with the
  hardware's top 10 on each reproducer (target 9 of 10), and bare-metal curves beside the WSL2
  ones.
- **M6: 3.16.** Pass the benchmark on 3.16's first beta (2027-05-04); keep 3.16 alphas in CI from
  3.16.0a3. **Number:** the benchmark's results on 3.14, 3.15 and 3.16 side by side.

After v1, in order: **M7** lock contention on objects' own mutexes (hook
`_PyCriticalSection_BeginSlow` and `_PyMutex_LockTimed`, both exported in 3.14.10 and 3.15.2,
*measured*; a mutex inside an object header is at offset 10, so the object is the mutex address
minus 10; its reproducer is R2, `bench/r2_modern_di.py shared`, whose threads at its own speed
wait on the locks that failed lock-free slot reads fall back to); **M8** native Windows x86-64; **M9** attaching to a running process with eBPF.

M0 to M2 already make a useful tool for one person; M3 is what makes it worth a stranger's
time.

---

## 9. Risks and open questions

- **CPython or Quansight ship their own detector.** Thomas Wouters said in June 2025 it was
  "being looked at"; Quansight's July 2026 write-up still used samply. If CPython adds one, it
  will likely land in `profiling.sampling` for 3.16 (feature freeze 2027-05-04). → Stinter's
  value is in naming objects, the immortal experiment and the benchmark, all of which survive a
  CPython counter. I searched the CPython tracker and Discourse again on 2026-12-04, before M0:
  nothing shipped or proposed (section 1.3), so the scope is unchanged. I look again before the
  0.1 release. And once
  M1 works, I propose upstream the thing that would make Stinter's patching unnecessary: a
  supported way to sample `_Py_DecRefShared` calls (a callback like `PyRefTracer`, which today
  reports only creation and destruction,
  [C API](https://docs.python.org/3.15/c-api/profiling.html)). If CPython takes it, Stinter
  becomes the report and the experiments on top. That is a fine outcome.
- **Internals change between 3.15 and 3.16.** CPython issue
  [153202](https://github.com/python/cpython/issues/153202) (Mark Shannon, opened 2026-07-06,
  open) proposes smaller reference-count fields for this build, which would move the header
  offsets. → Header offsets are asserted at startup, frame offsets come from the interpreter's
  own debug table, and the hooked function is exported for extensions, so a change shows up as a
  refusal from `doctor`, not a wrong answer. CI tracks 3.16 alphas from 3.16.0a3 (2026-12-15).
- **Call sites that skip `_Py_DecRefShared`.** `Py_DECREF` is an inline function that calls
  `_Py_DecRefShared` when the object belongs to another thread
  ([`refcount.h`](https://github.com/python/cpython/blob/v3.15.2/Include/refcount.h#L368-L388)),
  and a build optimised across the whole interpreter may put the function's loop into the
  caller instead, where the hook never sees it. In 3.15.2 the hook saw all three objects of R1
  at the expected rate (*measured* with the uprobe: about 1.27 million calls each in 2
  seconds), but that is one program. → `doctor` reads the interpreter's file and looks in every
  function it names for the shape of that loop: 4 subtracted from a register and a register
  compared with 2 (or 1), within 12 instructions before a compare-and-swap of the word at
  offset 16. On x86-64 the compare-and-swap is `lock cmpxchg`, on the word itself or
  through a register that was pointed at it, as GCC writes it; on aarch64 it is the `cas`
  instruction, the store of a load-and-store-exclusive pair, or a call to one of the
  compiler's `__aarch64_cas8_*` helpers, which is what the builds uv installs use. An
  increment adds where this subtracts, and the interpreter's other compare-and-swaps of that
  word don't test it against 2 first, so neither matches. `doctor` names the functions that have
  the shape and still ends `Ready.`, with the blind spot said after it. It is a search for a
  shape, not a proof: a copy compiled some other way is missed, so "none found" means that
  and no more. A stripped interpreter names only the functions it exports, and the ones that
  carry the loop are mostly not exported, so there `doctor` says it didn't look.

  It does happen, in every build read so far. *Measured* on 2026-12-08 with `doctor` on the
  four builds uv installs, and checked against the disassembly in `tuple_dealloc` and
  `cleanup_worklist` on x86-64 and in `tuple_dealloc` and `tee_next` on aarch64:

  - 3.15.2, x86-64, 9: `list_dealloc`, `tuple_dealloc`, `dict_dealloc`, `method_dealloc`,
    `subtype_dealloc`, `PyObject_ClearManagedDict`, `gc_collect_main`, `cleanup_worklist`,
    `_Py_DecRefSharedIsDead`.
  - 3.15.2, aarch64, 11: those without `method_dealloc`, and `tee_next`,
    `teedataobject_clear` and a `Py_DECREF` the compiler left out of line.
  - 3.14.10, x86-64, 17: all twelve above, `_PyFrame_ClearExceptCode`, and four bytecode
    handlers: `_TAIL_CALL_STORE_FAST`, `_TAIL_CALL_RETURN_VALUE`,
    `_TAIL_CALL_CALL_NON_PY_GENERAL`, `_TAIL_CALL_CALL_METHOD_DESCRIPTOR_FAST`.
  - 3.14.10, aarch64, 14: as on x86-64, without `method_dealloc` and the two `CALL`
    handlers.

  So what a list, tuple or dict still holds when it dies in a thread that doesn't own those
  objects is dropped where the tap can't see, on every build, and on 3.14.10 so is what a
  local held before it was assigned to. That fits two things seen earlier. A reference copied
  between locals was invisible on 3.14.10 and not on 3.15.2 (the end-to-end tests share
  objects through a bound method for that reason). And R1 on 3.14.10: the handler for calling
  a C callable (`_TAIL_CALL_CALL_NON_PY_GENERAL`) carries one copy of the loop on x86-64 and
  calls the function 7 times, and on aarch64 has no copy and calls it 8 times. On 3.14.10 R1
  takes and drops a reference to the partial itself on every call (its header shows the
  shared count in use after four threads have called it, on both builds), so on x86-64
  Stinter sees nothing shared in R1 and on the aarch64 build, under `qemu-aarch64`, it names
  `SHARED`. The x86-64 report is the one missing something. On hardware it is the same: on
  GitHub's arm64 runner R1 on 3.14.10 was a finding in 5 of 6 runs (2.5x to 3.4x, at least 9
  to 16% of the CPU time), and on the x86-64 runners in none of 6.

  A report's counts and costs are lower bounds because of this, which is how they are worded
  ("at least"); an object dropped only in these functions is not found at all.

  How much that is depends on the program and, more, on the build. *Measured* on
  2026-12-14 in WSL2 (Ryzen 9 8940HX) on the x86-64 builds uv installs, with uprobes
  counting calls of `_Py_DecRefShared` and first tries at each inline copy, 8 threads for
  2 seconds. The share is the inline drops out of both. These are counts taken under
  uprobes, which slow a program down: they say where its drops go and nothing about its
  speed.

  | Program | 3.15.2 | 3.14.10 |
  |---|---|---|
  | R1 `shared` | 0.3% | 98.2% |
  | R2 `shared` | 0.5% | 51.9% |
  | R3 `shared`, 200,000 points | 11.5% | 11.6% |
  | Jinja2 (`bench/lib_jinja2.py shared`) | 32.8% | 40.1% |
  | pydantic (`bench/lib_pydantic.py shared`) | 50.4% | 52.4% |
  | msgspec (`bench/lib_msgspec.py shared`) | 24.3% of 83,000 drops | 97.9% |
  | `deepcopy` from `ftscalingbench` | 0.6% | 53.2% |
  | Threads freeing tuples, lists and dicts of another thread's objects | 69.4% | 83.1% |

  Every run has 13,000 to 18,000 inline drops from start-up and the collector, which is
  all that R3's share and msgspec's on 3.15.2 are. On 3.15.2 the rest are in the functions
  that free things: `method_dealloc` and `tuple_dealloc` for Jinja2 (2.8 and 1.2 million
  of its 4.3 million), `dict_dealloc` for pydantic (1.7 of 2.0 million). On 3.14.10 they
  are mostly in three bytecode handlers, for returning, for calling a C callable and for
  calling a method descriptor, which is why R1 and msgspec are nearly all unseen there. So
  on 3.15.2 a report on R1, R2 or `deepcopy` misses under 1% of the shared drops and one
  on Jinja2 or pydantic a third to a half, and on 3.14.10's x86-64 build a report misses
  half or more on most of these programs. A count says a reference was dropped through the
  shared path, not that threads fought over it, so this bounds what a report can have
  missed and does not say it missed a finding. The aarch64 builds have not been counted
  this way.
- **A small finding is one machine's.** *Measured* on 2026-12-08 on GitHub's runners, 2 CPUs
  each, over three CI runs. R1 on 3.15.2 is one finding, `SHARED`, on x86-64 and aarch64 every
  time, and the controls are clean on both. R2's and R3's objects are never findings on the
  aarch64 runner (a Neoverse-N2). On the x86-64 runners they sit on the 1.5x bar, 1.4x to
  1.7x at 2 threads as at 8, and fall either side of it by the processor the job was given: 3
  to 13 findings on R2 and none on R3 on a Xeon 6975P-C, none on R2 and one on R3 on an EPYC
  7763.
  In time, R2's drops run 4 to 15 ns over the uncontended one on the x86-64 runners and 0.1
  to 10 ns over on the Neoverse-N2, most under 3. R3's own finding (section 7) needs more
  threads running at once than two CPUs give. So M4's number, findings identical on x86-64
  and aarch64, holds for R1 on 3.15 and for the controls; R1 on 3.14 differs for the reason
  above; and R2 and R3 are not shown either way. → An aarch64 machine with 8 or more cores
  settles R3. The bar on small x86-64 machines is section 4.3's known price.
- **Increments are invisible.** `Py_INCREF` on a shared object is an inline atomic add. → Counted
  as the mirror of decrements, and the cost figure is stated as a lower bound; the real gain
  comes from `try`.
- **Patching machine code in someone's process.** A bug crashes their program. → Refusal over
  risk (6.7), the trampoline tested against the real bytes of every supported build, and a
  plain-language `doctor`. `--dry-run` loads and checks without patching.
- **Pinning changes object lifetimes** for up to 256 objects. → By default only objects a pin
  can't change the reading of are pinned (4.4); `--no-pin` pins none; pinned objects are
  released before the report returns.
- **Pinning changed how fast the program ran.** *Measured* on 2026-12-04
  ([bench/results](bench/results/README.md)): with every hot object pinned, R2 at 16 threads
  ran about two thirds *faster* than on its own. The reason, *measured* the same day with no
  Stinter in the process (16 threads, 3.2 million resolves): CPython's lock-free read gives
  up on an object whose shared count field is exactly zero (`_Py_TryIncRefShared` in
  [pycore_object.h](https://github.com/python/cpython/blob/3.15/Include/internal/pycore_object.h)).
  modern-di's classes use `__slots__`, a slot read that gives up takes the holder's lock, and
  16 threads then meet on that lock: 25.1 million `sched_yield` calls and 1.08 million resolves
  a second. One more reference to each of the 12 objects on the resolve path changes nothing
  when it is counted in the owner's local field (22.6 million, 1.06 million a second), and
  when it is counted in the shared field, where a pin puts it, the field never returns to zero:
  2,160 `sched_yield` calls and 1.68 million resolves a second. No single object carries it
  (the largest alone is worth 18%). An object whose flag bits are already set is not affected,
  since its field is never zero. R1 is not affected: nothing there is read that way.
  → Settled in M1.4 (4.4): objects are named by matching what is alive at the end, and only an
  object with a flag set is pinned. *Measured* after the change, median of 5 runs at 16
  threads: R2 at 1.17 million resolves a second on its own, 1.18 under Stinter, 1.13 with
  `--no-pin`, and 1.75 with `--pin`, which is why a report made with `--pin` says so.
- **A name matched at the end can stand for more than one object.** If an object of the same
  type lived at the same address earlier in the run and died, its samples are counted with
  the one alive at the end (4.4). The lines are right either way; the name may be a sibling's.
  A pin rules it out from the moment it lands, for the objects that can be pinned harmlessly
  and for all of them with `--pin`. → Open. The interpreter can report every object's death
  (`PyRefTracer_SetTracer`, 3.13 and later), which would let the tap mark a hot address whose
  object died; it costs a call on every allocation and release, so it waits until a real
  program shows the wrong name.
- **R2 is not a reference-count problem at its own speed.** *Measured* on 2026-12-04: without
  pins every R2 object's median drop costs one or two steps of the counter, the objects
  together take about 9% of the CPU time, and the program spends its time waiting for the
  locks its failed lock-free reads fall back to. From run to run the report has no finding or
  one at the edge of the thresholds. "No reference-count contention found; look at lock
  waits" is the right answer for it until lock waits are measured (M7). → Settled 2026-12-04:
  R2 leaves M1's Test and is M7's lock-wait reproducer. M1.3 sets the thresholds from R1, its
  per-thread control and the `ftscalingbench` controls. Since M1.3 the cost test reads the
  mean drop, and at 16 threads R2's report has none to four findings, 1 to 2% of the CPU
  time each (2026-12-05).
- **R3's `points` is a lock wait, not a reference count.** *Measured* on 2026-12-05 (WSL2,
  CPython 3.15.2, 4 million points, each variant in its own process, processor load 53 to
  37%): `perf` puts the shared version's time in `list_item_impl`
  ([listobject.c](https://github.com/python/cpython/blob/3.15/Objects/listobject.c)), which
  falls back to `_PyCriticalSection_BeginSlow` and `sched_yield`. Every thread reads items of the one list
  of points, each item is a list only the main thread has touched, so its shared count field
  is zero, the lock-free read gives up (as in R2), and the read takes the list's lock, which
  every thread then waits on. Each thread's own floats for the query point alone take 8
  threads from 0.6x of one thread to 1.1x; a slice of the points made by each thread alone, to
  1.6x; both together, 4.6x. The tap sees only the floats. → Settled 2026-12-05: M2's Test
  asks for `query_point` and the line that hands it over; `points` joins R2 as M7's.
- **WSL2 numbers aren't bare-metal numbers.** Windows' hypervisor schedules WSL2's virtual
  CPUs, so timings are noisier than on bare metal. → Every chart says where it was measured; M5 adds
  bare-metal runs.
- **Booting Linux on this laptop for M5.** The laptop's GPU already misbehaves around sleep. →
  Boot from a USB drive, never install; M5 needs no GPU work.
- **The audience is early.** Free-threaded Python became supported in 3.14; most programs still
  run with the GIL. → The people who need it now are library maintainers adding free-threaded
  wheels, exactly the three hunt targets. The receipts in M3 are the launch.
- **Open:** whether `PyUnstable_SetImmortal` is relaxed to objects allocated by the calling
  thread (CPython issue [150865](https://github.com/python/cpython/issues/150865), opened
  2026-06-03, open). If it is, `try` could use a public API and the fix catalogue gains a row.
- **Open:** whether the 5% overhead (G3) holds at 16 threads on aarch64. No aarch64 machine
  with 16 cores was at hand. *Measured* on 2026-12-08 on GitHub's 2-CPU `ubuntu-24.04-arm`
  runner (Neoverse-N2): the timing costs 13.3 ns there, against 10 to 12 ns on the x86-64
  runners, and R2 at 8 threads ran -8.8%, +3.0%, -6.7% and +3.4% under Stinter (each the
  median of five rounds, alone and profiled in turn; four jobs), against -5.1% to -11.4% on
  x86-64 runners of the same size. This laptop held to two of its CPUs loses 10.1% the same
  way, and nothing it can measure with all 32 (+7.7% at 8 threads, -1.6% at 2, inside the
  spread between rounds). So where a program's threads take every CPU, sampling costs about
  10% on either processor, which G3 doesn't promise against; the collector's own CPU time is
  the likely cause and is not yet measured. The 1.5x cost bar against a mean baseline is
  settled in section 4.3.

---

## 10. References

Read on 2026-12-02 unless a date says otherwise.

**The evidence**

- Forum thread, nearest-neighbour benchmark (June 2025):
  <https://discuss.python.org/t/slower-performance-with-disable-gil-on-threaded-nearest-neighbor-benchmark-10m-points/95365>;
  its code: <https://github.com/basileMarchand/benchmark_python3.14_nogil>
- CPython issue 159157: <https://github.com/python/cpython/issues/159157>
- CPython issue 162227 (read 2026-12-04): <https://github.com/python/cpython/issues/162227>
- Quansight free-threaded-compatibility issue 117 (read 2026-12-04):
  <https://github.com/Quansight-Labs/free-threaded-compatibility/issues/117>
- modern-di issue 435: <https://github.com/modern-python/modern-di/issues/435>
- Quansight, Scaling NumPy on Free-Threaded Python (2026-07-29):
  <https://labs.quansight.org/blog/scaling-numpy-on-free-threaded-python>
- CPython issues 153202 and 150865: <https://github.com/python/cpython/issues/153202>,
  <https://github.com/python/cpython/issues/150865>

**CPython**

- Free-threading howto, 3.14 and 3.15: <https://docs.python.org/3.14/howto/free-threading-python.html>,
  <https://docs.python.org/3.15/howto/free-threading-python.html>
- Reference counting: <https://github.com/python/cpython/blob/3.15/Include/refcount.h>,
  <https://github.com/python/cpython/blob/3.15/Objects/object.c>, object header:
  <https://github.com/python/cpython/blob/3.15/Include/object.h>
- Object C API (immortal, deferred, uniquely referenced): <https://docs.python.org/3.15/c-api/object.html>
- Profiling and tracing C API (`PyRefTracer`): <https://docs.python.org/3.15/c-api/profiling.html>
- Debug offsets: <https://github.com/python/cpython/blob/3.15/Include/internal/pycore_debug_offsets.h>,
  PEP 768: <https://peps.python.org/768>
- Statistics build: <https://github.com/python/cpython/blob/3.15/Include/cpython/pystats.h>
- What's New in 3.15 (released 2026-10-09): <https://docs.python.org/3.15/whatsnew/3.15.html>;
  3.16 schedule, PEP 826: <https://peps.python.org/pep-0826/>
- `Tools/ftscalingbench`: <https://github.com/python/cpython/tree/main/Tools/ftscalingbench>
- `profiling.sampling`: <https://docs.python.org/3.15/library/profiling.sampling.html>

**Tools surveyed**

- py-free-threading guide: <https://py-free-threading.github.io/>, profiling
  <https://py-free-threading.github.io/profiling/>, debugging <https://py-free-threading.github.io/debugging/>
- ft_utils: <https://facebookincubator.github.io/ft_utils/local_api.html>,
  <https://facebookincubator.github.io/ft_utils/concurrency_api.html>
- cereggii: <https://github.com/dpdani/cereggii>
- perf c2c: <https://man7.org/linux/man-pages/man1/perf-c2c.1.html>; AMD IBS:
  <https://man7.org/linux/man-pages/man1/perf-amd-ibs.1.html>,
  <https://lore.kernel.org/lkml/20220525093938.4101-1-ravi.bangoria@amd.com/>
- samply: <https://github.com/mstange/samply>
- py-spy 0.4.4: <https://github.com/benfred/py-spy/releases/tag/v0.4.4>
- Scalene: <https://github.com/plasma-umass/scalene/releases>
- memray changelog: <https://bloomberg.github.io/memray/changelog.html>
- Coz: <https://github.com/plasma-umass/coz>
- VTune, Python code analysis (2026.1):
  <https://www.intel.com/content/www/us/en/docs/vtune-profiler/user-guide/2026-1/python-code-analysis.html>
- AMD uProf: <https://www.amd.com/en/developer/uprof.html>

**Building blocks**

- PyO3 0.30.1: <https://crates.io/crates/pyo3>; iced-x86 1.22.0: <https://crates.io/crates/iced-x86>;
  object 0.41.0: <https://crates.io/crates/object>; frida-gum 0.17.2:
  <https://crates.io/crates/frida-gum>; maturin 1.16.0: <https://pypi.org/project/maturin/>
- Hunt targets: pydantic-core <https://pypi.org/project/pydantic-core/>, msgspec
  <https://pypi.org/project/msgspec/>, Jinja2 <https://pypi.org/project/Jinja2/>, MarkupSafe
  <https://pypi.org/project/MarkupSafe/>

---

## Words used here

- **GIL (global interpreter lock):** the lock that let one thread at a time run Python code.
  **Free-threaded build:** CPython built without it (`python3.14t`, `python3.15t`).
- **Reference count:** the number of places that refer to an object; it is freed at zero.
  **Owner thread:** the thread that created the object; it updates a private count. **Shared
  count:** the second count every other thread updates with atomic instructions.
- **Contention:** several threads writing the same memory at once, so each waits for the
  others. **Sharing** without contention is harmless.
- **Atomic instruction:** a read-modify-write the processor performs as one indivisible step
  across cores. **Compare-and-swap:** an atomic "write this only if the value is still that".
- **Cache line:** the 64-byte block cores move between their caches. **Bouncing:** a line moving
  from core to core because each one writes it.
- **Immortal object:** one whose count is never changed and which is never freed (`None`,
  small integers, interned strings). **Deferred reference counting:** CPython skips counting
  references from Python frames for some objects, and finds them at garbage collection instead.
- **Uprobe:** a breakpoint the Linux kernel places in a program's code to run a probe; **eBPF**
  is the in-kernel language such probes are written in; **bpftrace** runs them.
- **IBS (AMD) and PEBS (Intel):** processor features that sample individual memory operations
  with their data addresses. **HITM:** a load that found the line modified in another core's
  cache. **`perf c2c`:** the Linux tool that reports those.
- **Trampoline:** a small piece of generated code that holds the instructions displaced by a
  patch and jumps back into the original function.
- **Time stamp counter:** a per-core clock the processor increments at a fixed rate, read in a
  few nanoseconds.
- **Ring buffer:** a fixed-size circular array one thread writes and another reads, without
  locks.
- **Geometric sampling:** choosing the gap to the next sample at random, so samples never line up
  with a loop.
- **BOLT:** a tool that reorders a compiled program's code for speed; it splits functions into hot
  and `.cold` parts.
- **WSL2:** Windows' Linux virtual machine. **Bare metal:** Linux booted directly on the hardware.
