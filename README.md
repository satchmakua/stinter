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

**Status:** walking skeleton, 2026-12-04. The project builds, and `stinter doctor` finds the
interpreter functions the sampler will hook. The sampler and the report above are not built yet;
[ROADMAP.md](ROADMAP.md) has the order.

---

## Run it

Stinter builds on Linux, which includes WSL2. It is not on PyPI yet, so it runs from a checkout.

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

   It prints the interpreter, the platform, and the address and first bytes of the two
   interpreter functions Stinter needs, then ends with `Ready.` and exit status 0:

   ```text
   Stinter 0.0.1 doctor

     Interpreter  CPython 3.15.2, free-threaded, GIL off
     Platform     Linux x86_64
     Symbol       _Py_DecRefShared at 0x1801080
                  starts 48 8b 47 10 48 8d 48 fc 48 83 f8 02 0f 92 c2 0f 82 2b d6 38
     Symbol       _Py_SetImmortal at 0xdf5880
                  starts 48 8b 47 18 f6 80 b9 00 00 00 40 75 24 8b 47 0c 83 f8 ff 74

   Ready. Everything the tap hooks is here. This build only looks; the sampler isn't in it yet.
   ```

   On an interpreter Stinter can't profile it says why, ends with `Not ready.` and exits 1.

### Commands

| Command | What it does |
|---|---|
| `uv sync` | Build the tap and install everything |
| `uv run python -m stinter doctor` | Check the interpreter |
| `uv run pytest` | Python tests |
| `cargo test` | Rust tests (no Python needed) |
| `uv run ruff check . && uv run ruff format --check .` | Lint and format check |
| `uv run pydoclint python && uv run mypy` | Docstring and type checks |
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
| [DESIGN.md](DESIGN.md) | The full design and rationale, the single source of truth. |
| [ROADMAP.md](ROADMAP.md) | The milestone checklist: the plan and what's done. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Conventions for commits and pull requests. |
| [`docs/`](docs/) | Longer notes and architecture decisions (ADRs). |

## Tech stack

Rust 1.96 for the tap (PyO3 0.30), Python 3.14+ with the standard library only for the command
line, built into one wheel by maturin 1.16. uv for environments, pytest and `cargo test` for
tests, Ruff, mypy, pydoclint and Clippy for lint.

## Licence

MIT, see [LICENSE](LICENSE).
