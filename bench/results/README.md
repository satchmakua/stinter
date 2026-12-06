# Results

Every number on this page was measured by `bench/hunt.py`, which rewrote the page from them; rerunning it replaces them all. Rates are millions of calls a second, all threads together; a speedup is the rate at the most threads over the rate at one. Charts have logarithmic axes, so a curve that scales perfectly runs along the dashed line.

- **CPython 3.15.2**, free-threaded, measured 2026-12-05 on AMD Ryzen 9 8940HX with Radeon Graphics (32 CPUs), Linux 6.18.58.1-microsoft-standard-WSL2 at commit `3f9db29`. Threads 1, 2, 4, 8, 16; every point is the median of 5 runs of 2 s after one warm-up (R3: 10,000,000 points, timed by itself). Processor load when each program started: 17% to 99%.
- **CPython 3.14.10**, free-threaded, measured 2026-12-06 on AMD Ryzen 9 8940HX with Radeon Graphics (32 CPUs), Linux 6.18.58.1-microsoft-standard-WSL2 at commit `3f9db29`. Threads 1, 2, 4, 8, 16; every point is the median of 5 runs of 2 s after one warm-up (R3: 10,000,000 points, timed by itself). Processor load when each program started: 15% to 94%.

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
| R2: modern-di's singleton | 3.15.2 | 0.990, 0.35x | 31.94, 6.84x | none |
| R2: modern-di's singleton | 3.14.10 | 0.978, 0.41x | 4.15, 0.97x | none |
| R3: nearest neighbour | 3.15.2 | 1.36, 0.67x | 20.93, 7.09x | none |
| R3: nearest neighbour | 3.14.10 | 1.38, 0.55x | 14.44, 4.48x | none |
| pydantic 2.14.4 | 3.15.2 | 0.467, 2.48x | 0.522, 3.39x | none |
| pydantic 2.14.4 | 3.14.10 | 0.459, 2.51x | 0.452, 2.63x | none |
| msgspec 0.23.0 | 3.15.2 | 5.72, 6.37x | 5.45, 6.68x | none |
| msgspec 0.23.0 | 3.14.10 | 5.10, 5.86x | 8.23, 9.13x | none |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.15.2 | 0.0408, 3.46x | 0.0383, 3.02x | Markup, str.__new__, cell |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.14.10 | 0.0292, 2.16x | 0.0286, 2.10x | Markup, Markup.__new__ |
| A control: thread-local arithmetic | 3.15.2 | 2.80, 6.03x | – | none |
| A control: thread-local arithmetic | 3.14.10 | 4.47, 9.22x | – | none |

## Findings and what fixing them is worth

Every finding `stinter run` printed at 16 threads, with its share of the threads' CPU time (a lower bound) and the gain `stinter try --immortal` measured at 16 threads. A finding that gains less than 10% counts as false (DESIGN.md §7.2).

| Program | CPython | Object | Type | Share | Gain, immortal | Verdict |
|---|---|---|---|---:|---:|---|
| R1: one functools.partial | 3.15.2 | `SHARED` | `functools.partial` | 17.7% | 79.62x | real |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.15.2 | `Markup` | `type` | 5.7% | 1.21x | real |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.15.2 | `str.__new__` | `builtin_function_or_method` | 2.5% | 1.21x | real |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.15.2 | `cell` | `cell` | 1.2% | – | not tried: no module global holds it |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.14.10 | `Markup` | `type` | 6.6% | 1.40x | real |
| Jinja2 3.1.6 with MarkupSafe 3.0.4 | 3.14.10 | `Markup.__new__` | `staticmethod` | 1.9% | 1.08x | false: under 10% |
| ftscalingbench `instantiate_namedtuple` | 3.14.10 | `MyNamedTuple` | `type` | 11.7% | 1.45x | real |
| ftscalingbench `instantiate_namedtuple` | 3.14.10 | `MyNamedTuple.__new__` | `staticmethod` | 5.8% | 1.20x | real |
| ftscalingbench `instantiate_namedtuple` | 3.14.10 | `type.__new__` | `builtin_function_or_method` | 1.3% | 1.04x | false: under 10% |
| ftscalingbench `instantiate_typing_namedtuple` | 3.14.10 | `MyTypingNamedTuple` | `type` | 11.9% | 1.41x | real |
| ftscalingbench `instantiate_typing_namedtuple` | 3.14.10 | `MyTypingNamedTuple.__new__` | `staticmethod` | 5.5% | 1.16x | real |
| ftscalingbench `instantiate_typing_namedtuple` | 3.14.10 | `type.__new__` | `builtin_function_or_method` | 1.3% | 1.04x | false: under 10% |
| ftscalingbench `descriptor` | 3.14.10 | `MyClassWithDescriptor.attr` | `ftscalingbench.MyDescriptor` | 38.3% | – | not tried: ftscalingbench:MyClassWithDescriptor.attr is immortal already, so there is nothing to try. `try` reaches an object through a module global. To test a fix for an object no global holds, apply the fix and compare the two programs with `stinter curve`. |
| ftscalingbench `descriptor` | 3.14.10 | `MyDescriptor.__get__` | `function` | 4.0% | 1.62x | real |
| ftscalingbench `deepcopy` | 3.15.2 | `_atomic_types` | `frozenset` | 33.3% | 3.81x | real |
| ftscalingbench `enum_attr` | 3.14.10 | `MyEnum.Y` | `ftscalingbench.MyEnum` | 17.1% | 1.36x | real |
| ftscalingbench `enum_attr` | 3.14.10 | `MyEnum.Z` | `ftscalingbench.MyEnum` | 15.4% | 1.23x | real |
| ftscalingbench `enum_attr` | 3.14.10 | `MyEnum.X` | `ftscalingbench.MyEnum` | 7.9% | 1.29x | real |

## Controls

Programs where the right answer is no finding (DESIGN.md §7.1): each fixed program, the local control, and the `ftscalingbench` benchmarks that scale.

| Program | CPython | Findings |
|---|---|---|
| R1: one functools.partial, fixed | 3.15.2 | none |
| R1: one functools.partial, fixed | 3.14.10 | none |
| R2: modern-di's singleton, fixed | 3.15.2 | `Scope.APP` |
| R2: modern-di's singleton, fixed | 3.14.10 | `Scope.APP`, `UNSET` |
| R3: nearest neighbour, fixed | 3.15.2 | none |
| R3: nearest neighbour, fixed | 3.14.10 | none |
| pydantic 2.14.4, fixed | 3.15.2 | none |
| pydantic 2.14.4, fixed | 3.14.10 | none |
| msgspec 0.23.0, fixed | 3.15.2 | none |
| msgspec 0.23.0, fixed | 3.14.10 | none |
| Jinja2 3.1.6 with MarkupSafe 3.0.4, fixed | 3.15.2 | `Markup`, `str.__new__`, `cell` |
| Jinja2 3.1.6 with MarkupSafe 3.0.4, fixed | 3.14.10 | `Markup`, `Markup.__new__` |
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
| `classmethod_call` | 8.60x | 8.64x |
| `cmodule_function` | 8.22x | 9.01x |
| `context_manager` | 9.31x | 9.48x |
| `create_closure` | 8.45x | 8.76x |
| `create_dict` | 8.40x | 8.70x |
| `create_pyobject` | 8.56x | 8.66x |
| `deepcopy` | **1.79x** | **0.30x** |
| `descriptor` | 7.57x | **0.15x** |
| `enum_attr` | 8.64x | **0.37x** |
| `generator` | 9.68x | 8.72x |
| `instantiate_dataclass` | 8.82x | 7.49x |
| `instantiate_namedtuple` | 9.45x | **0.58x** |
| `instantiate_typing_namedtuple` | 8.76x | **0.58x** |
| `load_string_const` | 10.87x | 8.24x |
| `load_tuple_const` | 8.16x | 8.94x |
| `method_caller` | 8.45x | 8.76x |
| `module_function` | 7.66x | 9.59x |
| `mult_constant` | 7.42x | 7.65x |
| `object_cfunction` | 7.76x | 9.79x |
| `object_lookup_special` | 9.26x | 8.96x |
| `pyfunction` | 10.56x | 8.70x |
| `pymethod` | 8.68x | 8.74x |
| `setattr_non_interned` | 8.89x | 8.44x |
| `staticmethod_call` | 7.49x | 8.23x |
| `super_call` | **2.94x** | **1.66x** |
| `thread_local_read` | 8.01x | 7.57x |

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
