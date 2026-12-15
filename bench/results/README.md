# Results

Every number on this page was measured by `bench/hunt.py`, which rewrote the page from them; rerunning it replaces them all. Rates are millions of calls a second, all threads together; a speedup is the rate at the most threads over the rate at one. Charts have logarithmic axes, so a curve that scales perfectly runs along the dashed line.

- **CPython 3.15.2**, free-threaded, on AMD Ryzen 9 8940HX with Radeon Graphics (32 CPUs), Linux 6.18.58.1-microsoft-standard-WSL2; measured R1, R3, pydantic, msgspec, the control on 2026-12-05 at commit `3f9db29`; R2, Jinja2, R4 on 2026-12-06 at commit `4133a25`. Threads 1, 2, 4, 8, 16; every point is the median of 5 runs of 2 s after one warm-up (R3: 10,000,000 points, timed by itself). Processor load when each program started: 3% to 99%.
- **CPython 3.14.10**, free-threaded, on AMD Ryzen 9 8940HX with Radeon Graphics (32 CPUs), Linux 6.18.58.1-microsoft-standard-WSL2; measured R1, R3, pydantic, msgspec, the control on 2026-12-06 at commit `3f9db29`; R2, Jinja2, R4 on 2026-12-06 at commit `4133a25`. Threads 1, 2, 4, 8, 16; every point is the median of 5 runs of 2 s after one warm-up (R3: 10,000,000 points, timed by itself). Processor load when each program started: 0% to 100%.

To rerun it, on each interpreter in turn (an hour or two each):

```bash
python bench/hunt.py
```

## Summary

Each program at 16 threads, as written and with its fix: the rate, then the speedup over one thread.

| Program | CPython | As written | Fixed | Findings |
|---|---|---:|---:|---|
| R1: one functools.partial | 3.15.2 | 3.19, 0.13x | 148.04, 4.59x | SHARED |
| R1: one functools.partial | 3.14.10 | 6.54, 0.23x | 212.82, 15.94x | none |
| R2: modern-di's singleton | 3.15.2 | 0.979, 0.26x | 63.70, 11.40x | none |
| R2: modern-di's singleton | 3.14.10 | 1.15, 0.31x | 5.67, 1.03x | CONTAINER.providers_registry |
| R3: nearest neighbour | 3.15.2 | 1.36, 0.67x | 20.93, 7.09x | none |
| R3: nearest neighbour | 3.14.10 | 1.38, 0.55x | 14.44, 4.48x | none |
| pydantic 2.14.4 | 3.15.2 | 0.467, 2.48x | 0.522, 3.39x | none |
| pydantic 2.14.4 | 3.14.10 | 0.459, 2.51x | 0.452, 2.63x | none |
| msgspec 0.23.0 | 3.15.2 | 5.72, 6.37x | 5.45, 6.68x | none |
| msgspec 0.23.0 | 3.14.10 | 5.10, 5.86x | 8.23, 9.13x | none |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.15.2 | 0.0353, 5.05x | 0.0491, 3.48x | Markup, str.__new__, cell |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.14.10 | 0.0330, 2.23x | 0.0328, 2.16x | Markup, Markup.__new__ |
| A control: thread-local arithmetic | 3.15.2 | 2.80, 6.03x | – | none |
| A control: thread-local arithmetic | 3.14.10 | 4.47, 9.22x | – | none |

A finding of "none" means no object passed Stinter's thresholds, not that no reference count is fought over. Every build of CPython measured here drops some shared references inside other functions, where Stinter can't count them ([DESIGN.md](../../DESIGN.md), section 9). Counted with uprobes on 2026-12-14, on the same machine and builds at 8 threads: on 3.15.2 that is under 1% of the shared drops of R1, R2 and `deepcopy`, a third of Jinja2's and half of pydantic's; on 3.14.10 it is 98% of R1's and of msgspec's and about half of R2's, pydantic's and `deepcopy`'s. So R1's and msgspec's "none" on 3.14.10 says Stinter couldn't look, not that it looked and found nothing.

## Findings and what fixing them is worth

Every finding `stinter run` printed at 16 threads, with its share of the threads' CPU time (a lower bound) and the gain `stinter try --immortal` measured at 16 threads. A finding that gains less than 10% counts as false (DESIGN.md §7.2).

| Program | CPython | Object | Type | Share | Gain, immortal | Verdict |
|---|---|---|---|---:|---:|---|
| R1: one functools.partial | 3.15.2 | `SHARED` | `functools.partial` | 17.7% | 79.62x | real |
| R2: modern-di's singleton | 3.14.10 | `CONTAINER.providers_registry` | `modern_di.registries.providers_registry.ProvidersRegistry` | 1.1% | 1.04x | false: under 10% |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.15.2 | `Markup` | `type` | 6.4% | 1.28x | real |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.15.2 | `str.__new__` | `builtin_function_or_method` | 2.8% | 1.21x | real |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.15.2 | `cell` | `cell` | 1.4% | – | not tried: no module global holds it |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.14.10 | `Markup` | `type` | 6.6% | 1.38x | real |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.14.10 | `Markup.__new__` | `staticmethod` | 2.1% | 1.03x | false: under 10% |
| ftscalingbench `instantiate_namedtuple` | 3.14.10 | `MyNamedTuple` | `type` | 15.2% | 1.47x | real |
| ftscalingbench `instantiate_namedtuple` | 3.14.10 | `MyNamedTuple.__new__` | `staticmethod` | 5.8% | 1.32x | real |
| ftscalingbench `instantiate_namedtuple` | 3.14.10 | `type.__new__` | `builtin_function_or_method` | 1.1% | 1.02x | false: under 10% |
| ftscalingbench `instantiate_typing_namedtuple` | 3.14.10 | `MyTypingNamedTuple` | `type` | 14.9% | 1.45x | real |
| ftscalingbench `instantiate_typing_namedtuple` | 3.14.10 | `MyTypingNamedTuple.__new__` | `staticmethod` | 5.9% | 1.33x | real |
| ftscalingbench `instantiate_typing_namedtuple` | 3.14.10 | `type.__new__` | `builtin_function_or_method` | 1.2% | 1.09x | false: under 10% |
| ftscalingbench `descriptor` | 3.14.10 | `MyClassWithDescriptor.attr` | `ftscalingbench.MyDescriptor` | 45.1% | 3.31x | real |
| ftscalingbench `descriptor` | 3.14.10 | `MyDescriptor.__get__` | `function` | 4.6% | 1.58x | real |
| ftscalingbench `deepcopy` | 3.15.2 | `_atomic_types` | `frozenset` | 35.0% | 3.81x | real |
| ftscalingbench `enum_attr` | 3.14.10 | `MyEnum.Y` | `ftscalingbench.MyEnum` | 16.8% | 1.68x | real |
| ftscalingbench `enum_attr` | 3.14.10 | `MyEnum.Z` | `ftscalingbench.MyEnum` | 15.9% | 1.32x | real |
| ftscalingbench `enum_attr` | 3.14.10 | `MyEnum.X` | `ftscalingbench.MyEnum` | 7.3% | 1.34x | real |

## Controls

Programs where the right answer is no finding (DESIGN.md §7.1): each fixed program, the local control, and the `ftscalingbench` benchmarks that scale. A finding there that `try` shows is worth 10% or more is real: the fix leaves that object shared (Jinja2's per-thread environments still escape through the one `Markup` class). Any other is a false finding.

| Program | CPython | Findings |
|---|---|---|
| R1: one functools.partial, fixed | 3.15.2 | none |
| R1: one functools.partial, fixed | 3.14.10 | none |
| R2: modern-di's singleton, fixed | 3.15.2 | `Scope.APP`, 1.07x: a false finding |
| R2: modern-di's singleton, fixed | 3.14.10 | `Scope.APP`, 1.91x: shared by the fix too; `UNSET`, 1.02x: a false finding |
| R3: nearest neighbour, fixed | 3.15.2 | none |
| R3: nearest neighbour, fixed | 3.14.10 | none |
| pydantic 2.14.4, fixed | 3.15.2 | none |
| pydantic 2.14.4, fixed | 3.14.10 | none |
| msgspec 0.23.0, fixed | 3.15.2 | none |
| msgspec 0.23.0, fixed | 3.14.10 | none |
| Jinja2 3.1.6 with MarkupSafe 3.0.4, fixed | 3.15.2 | `Markup`, 1.18x: shared by the fix too; `str.__new__`, 1.26x: shared by the fix too; `cell`: a false finding |
| Jinja2 3.1.6 with MarkupSafe 3.0.4, fixed | 3.14.10 | `Markup`, 1.46x: shared by the fix too; `Markup.__new__`, 1.07x: a false finding |
| A control: thread-local arithmetic | 3.15.2 | none |
| A control: thread-local arithmetic | 3.14.10 | none |
| ftscalingbench `object_cfunction` | 3.15.2 | none |
| ftscalingbench `object_cfunction` | 3.14.10 | none |
| ftscalingbench `cmodule_function` | 3.15.2 | none |
| ftscalingbench `cmodule_function` | 3.14.10 | none |
| ftscalingbench `object_lookup_special` | 3.15.2 | none |
| ftscalingbench `object_lookup_special` | 3.14.10 | none |
| ftscalingbench `context_manager` | 3.15.2 | none |
| ftscalingbench `context_manager` | 3.14.10 | none |
| ftscalingbench `mult_constant` | 3.15.2 | none |
| ftscalingbench `mult_constant` | 3.14.10 | none |
| ftscalingbench `generator` | 3.15.2 | none |
| ftscalingbench `generator` | 3.14.10 | none |
| ftscalingbench `pymethod` | 3.15.2 | none |
| ftscalingbench `pymethod` | 3.14.10 | none |
| ftscalingbench `pyfunction` | 3.15.2 | none |
| ftscalingbench `pyfunction` | 3.14.10 | none |
| ftscalingbench `module_function` | 3.15.2 | none |
| ftscalingbench `module_function` | 3.14.10 | none |
| ftscalingbench `load_string_const` | 3.15.2 | none |
| ftscalingbench `load_string_const` | 3.14.10 | none |
| ftscalingbench `load_tuple_const` | 3.15.2 | none |
| ftscalingbench `load_tuple_const` | 3.14.10 | none |
| ftscalingbench `create_pyobject` | 3.15.2 | none |
| ftscalingbench `create_pyobject` | 3.14.10 | none |
| ftscalingbench `create_closure` | 3.15.2 | none |
| ftscalingbench `create_closure` | 3.14.10 | none |
| ftscalingbench `create_dict` | 3.15.2 | none |
| ftscalingbench `create_dict` | 3.14.10 | none |
| ftscalingbench `thread_local_read` | 3.15.2 | none |
| ftscalingbench `thread_local_read` | 3.14.10 | none |
| ftscalingbench `method_caller` | 3.15.2 | none |
| ftscalingbench `method_caller` | 3.14.10 | none |
| ftscalingbench `instantiate_dataclass` | 3.15.2 | none |
| ftscalingbench `instantiate_dataclass` | 3.14.10 | none |
| ftscalingbench `instantiate_namedtuple` | 3.15.2 | none |
| ftscalingbench `instantiate_typing_namedtuple` | 3.15.2 | none |
| ftscalingbench `classmethod_call` | 3.15.2 | none |
| ftscalingbench `classmethod_call` | 3.14.10 | none |
| ftscalingbench `staticmethod_call` | 3.15.2 | none |
| ftscalingbench `staticmethod_call` | 3.14.10 | none |
| ftscalingbench `descriptor` | 3.15.2 | none |
| ftscalingbench `setattr_non_interned` | 3.15.2 | none |
| ftscalingbench `setattr_non_interned` | 3.14.10 | none |
| ftscalingbench `enum_attr` | 3.15.2 | none |

## R1: one functools.partial

Every thread calls one module-level `functools.partial` ([CPython issue 159157](https://github.com/python/cpython/issues/159157)).

Fixed: a partial per thread over the thread's own copy of the function.

```bash
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py perthread 2 {threads}
```

![R1: one functools.partial on CPython 3.15.2](svg/r1-3.15.2.svg)
![R1: one functools.partial on CPython 3.14.10](svg/r1-3.14.10.svg)

## R2: modern-di's singleton

Every thread resolves one singleton from one modern-di 3.4.0 container ([modern-di issue 435](https://github.com/modern-python/modern-di/issues/435)). Its threads wait on locks more than they fight over counters (DESIGN.md §9), so its report has no finding, or a few at the edge of the thresholds.

Fixed: a container, provider and singleton per thread.

```bash
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r2_modern_di.py shared 2 {threads}
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r2_modern_di.py isolated 2 {threads}
```

![R2: modern-di's singleton on CPython 3.15.2](svg/r2-3.15.2.svg)
![R2: modern-di's singleton on CPython 3.14.10](svg/r2-3.14.10.svg)

## R3: nearest neighbour

Threads search one list of 3-D points for the nearest to one query point, as in [the forum thread](https://discuss.python.org/t/slower-performance-with-disable-gil-on-threaded-nearest-neighbor-benchmark-10m-points/95365). The rate is distance checks a second.

Fixed: each thread reads its own copy of the query point and a slice of the points made for itself.

```bash
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r3_nearest.py shared {threads} --points 10000000
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/r3_nearest.py own-all {threads} --points 10000000
```

![R3: nearest neighbour on CPython 3.15.2](svg/r3-3.15.2.svg)
![R3: nearest neighbour on CPython 3.14.10](svg/r3-3.14.10.svg)

## pydantic 2.14.4

Every thread validates its own copy of one JSON order through one module-level `TypeAdapter`, as a web server's request threads share one model's validator.

Fixed: a `TypeAdapter` per thread.

```bash
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/lib_pydantic.py shared 2 {threads}
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/lib_pydantic.py perthread 2 {threads}
```

![pydantic 2.14.4 on CPython 3.15.2](svg/pydantic-3.15.2.svg)
![pydantic 2.14.4 on CPython 3.14.10](svg/pydantic-3.14.10.svg)

## msgspec 0.23.0

Every thread decodes its own copy of one JSON order into `Struct` types through one module-level `Decoder`.

Fixed: a `Decoder` per thread.

```bash
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/lib_msgspec.py shared 2 {threads}
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/lib_msgspec.py perthread 2 {threads}
```

![msgspec 0.23.0 on CPython 3.15.2](svg/msgspec-3.15.2.svg)
![msgspec 0.23.0 on CPython 3.14.10](svg/msgspec-3.14.10.svg)

## Jinja2 3.1.6 with MarkupSafe 3.0.4

Every thread renders one page through one module-level `Environment` and compiled `Template`, with autoescaping on.

Fixed: an `Environment` and compiled template per thread.

```bash
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/lib_jinja2.py shared 2 {threads}
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/lib_jinja2.py perthread 2 {threads}
```

![Jinja2 3.1.6 with MarkupSafe 3.0.4 on CPython 3.15.2](svg/jinja2-3.15.2.svg)
![Jinja2 3.1.6 with MarkupSafe 3.0.4 on CPython 3.14.10](svg/jinja2-3.14.10.svg)

## A control: thread-local arithmetic

Each thread folds a list of floats only it has into a running sum. Nothing is shared, so the report must have no finding.

```bash
python -m stinter curve --rate 'calls/s=([\d.]+)M' -- python bench/local_compute.py local 2 {threads}
```

![A control: thread-local arithmetic on CPython 3.15.2](svg/local-3.15.2.svg)
![A control: thread-local arithmetic on CPython 3.14.10](svg/local-3.14.10.svg)

## R4: CPython's scaling benchmarks

`bench/r4_ftscaling.py` runs each of `ftscalingbench`'s benchmarks on the same harness. A benchmark whose speedup at 16 threads is under 4x (in bold) is in R4, and hunted in like the programs above; the rest are controls.

| Benchmark | CPython 3.15.2 | CPython 3.14.10 |
|---|---:|---:|
| `classmethod_call` | 9.12x | 8.85x |
| `cmodule_function` | 9.58x | 9.77x |
| `context_manager` | 10.84x | 9.70x |
| `create_closure` | 10.00x | 9.41x |
| `create_dict` | 9.54x | 9.40x |
| `create_pyobject` | 9.76x | 10.19x |
| `deepcopy` | **1.88x** | **0.30x** |
| `descriptor` | 8.23x | **0.14x** |
| `enum_attr` | 13.12x | **0.26x** |
| `generator` | 10.43x | 9.71x |
| `instantiate_dataclass` | 10.45x | 8.63x |
| `instantiate_namedtuple` | 9.41x | **0.51x** |
| `instantiate_typing_namedtuple` | 10.02x | **0.66x** |
| `load_string_const` | 10.32x | 10.05x |
| `load_tuple_const` | 8.03x | 9.19x |
| `method_caller` | 10.70x | 9.52x |
| `module_function` | 7.52x | 9.88x |
| `mult_constant` | 10.47x | 9.06x |
| `object_cfunction` | 10.09x | 9.05x |
| `object_lookup_special` | 10.46x | 10.17x |
| `pyfunction` | 11.28x | 8.36x |
| `pymethod` | 7.45x | 9.93x |
| `setattr_non_interned` | 8.17x | 9.27x |
| `staticmethod_call` | 8.49x | 8.91x |
| `super_call` | **2.35x** | **1.69x** |
| `thread_local_read` | 9.18x | 8.71x |

### ftscalingbench `deepcopy`

![ftscalingbench `deepcopy` on CPython 3.15.2](svg/r4-deepcopy-3.15.2.svg)
![ftscalingbench `deepcopy` on CPython 3.14.10](svg/r4-deepcopy-3.14.10.svg)

### ftscalingbench `descriptor`

![ftscalingbench `descriptor` on CPython 3.14.10](svg/r4-descriptor-3.14.10.svg)

### ftscalingbench `enum_attr`

![ftscalingbench `enum_attr` on CPython 3.14.10](svg/r4-enum_attr-3.14.10.svg)

### ftscalingbench `instantiate_namedtuple`

![ftscalingbench `instantiate_namedtuple` on CPython 3.14.10](svg/r4-instantiate_namedtuple-3.14.10.svg)

### ftscalingbench `instantiate_typing_namedtuple`

![ftscalingbench `instantiate_typing_namedtuple` on CPython 3.14.10](svg/r4-instantiate_typing_namedtuple-3.14.10.svg)

### ftscalingbench `super_call`

![ftscalingbench `super_call` on CPython 3.15.2](svg/r4-super_call-3.15.2.svg)
![ftscalingbench `super_call` on CPython 3.14.10](svg/r4-super_call-3.14.10.svg)

## Earlier measurements

[2026-12-04](2026-12-04.md): R1 before and after its fix, the first `try`, and what the sampler costs.
