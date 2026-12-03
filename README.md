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
object's counter switched off and prints both curves. On my machine, for the shared
`functools.partial` in CPython issue 159157, that took 16 threads from 3.0 million to 182.7
million calls a second.

It needs no root, no hardware counters and no special Python build, so it works in containers,
CI and WSL2. Planned for Linux x86-64 and aarch64, CPython 3.14t and 3.15t, installed from PyPI
into the free-threaded environment.

**Status:** design draft, 2026-12-02. Nothing is built yet.

[Design](DESIGN.md)

## Licence

MIT.
