"""Decide whether the running interpreter is one Stinter can profile.

Stinter measures a cost that exists only on free-threaded CPython with the GIL off,
and its tap depends on interpreter internals that are checked per minor version
(DESIGN.md §3.1, §3.2 and §6.6). Anything else is refused with a plain reason.
"""

import platform
import sys
import sysconfig
from dataclasses import dataclass

SUPPORTED_VERSIONS: tuple[tuple[int, int], ...] = ((3, 14), (3, 15))
"""The CPython minor versions whose internals the tap has been checked against."""

SUPPORTED_MACHINES: tuple[str, ...] = ("x86_64", "aarch64")
"""The processor architectures the tap can patch, as `platform.machine` names them."""

GIL_REFUSAL = (
    "This interpreter is running with the GIL, so threads can't contend on reference "
    "counts. Run under python3.14t or python3.15t with the GIL off."
)
"""What a GIL build, or a free-threaded build with the GIL switched back on, is told."""

DEBUG_REFUSAL = (
    "This interpreter is a debug build, and a debug build drops shared references through "
    "_Py_DecRefSharedDebug, not through the function Stinter hooks, so Stinter would see "
    "almost none of them. Use a release build of the same version."
)
"""What a build that counts references for debugging (``--with-pydebug``) is told.

There ``Py_DECREF`` calls ``_Py_DecRefSharedDebug`` with the file and line
(https://github.com/python/cpython/blob/v3.15.2/Include/refcount.h#L342-L363).
"""


@dataclass(frozen=True, slots=True)
class Interpreter:
    """The facts about a Python interpreter that decide whether Stinter supports it.

    Attributes:
        implementation: The implementation's name, such as ``CPython``.
        version: The major and minor version, such as ``(3, 15)``.
        version_text: The full version for display, such as ``3.15.2``.
        free_threaded: True when the interpreter was built without the GIL.
        gil_enabled: True when the GIL is on right now. A free-threaded build turns
            it back on when an extension module asks for it.
        system: The operating system, such as ``Linux``.
        machine: The processor architecture, such as ``x86_64``.
        ref_debug: True when the build counts every reference for debugging
            (``Py_REF_DEBUG``, which ``--with-pydebug`` turns on).
    """

    implementation: str
    version: tuple[int, int]
    version_text: str
    free_threaded: bool
    gil_enabled: bool
    system: str
    machine: str
    ref_debug: bool = False

    def describe(self) -> str:
        """Describe the interpreter in one line.

        Returns:
            Text such as ``CPython 3.15.2, free-threaded, GIL off``.
        """
        build = "free-threaded" if self.free_threaded else "GIL build"
        if self.ref_debug:
            build += ", debug build"
        gil = "GIL on" if self.gil_enabled else "GIL off"
        return f"{self.implementation} {self.version_text}, {build}, {gil}"


def current() -> Interpreter:
    """Gather the facts about the interpreter running this code.

    Returns:
        The running interpreter, described as it is at the moment of the call: the
        GIL can come back on later if an extension module asks for it.
    """
    return Interpreter(
        implementation=platform.python_implementation(),
        version=(sys.version_info.major, sys.version_info.minor),
        version_text=platform.python_version(),
        free_threaded=bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
        gil_enabled=sys._is_gil_enabled(),
        system=platform.system(),
        machine=platform.machine(),
        # Only a build with Py_REF_DEBUG keeps the count this function reports.
        ref_debug=hasattr(sys, "gettotalrefcount"),
    )


def refusal(interpreter: Interpreter) -> str | None:
    """Return why Stinter can't profile `interpreter`, or None when it can.

    The checks run from the most basic mismatch to the most specific, so the reason
    given is the first thing to fix.

    Args:
        interpreter: The interpreter to judge.

    Returns:
        A sentence to print as the refusal, or None for a supported interpreter.
    """
    if interpreter.implementation != "CPython":
        return (
            f"Stinter reads CPython's own reference counts; {interpreter.implementation} "
            "keeps its objects another way."
        )
    if not interpreter.free_threaded or interpreter.gil_enabled:
        return GIL_REFUSAL
    if interpreter.version not in SUPPORTED_VERSIONS:
        supported = " and ".join(f"{major}.{minor}" for major, minor in SUPPORTED_VERSIONS)
        return (
            f"Stinter's tap is checked against free-threaded CPython {supported}; this is "
            f"{interpreter.version_text}, and its internals may have moved."
        )
    if interpreter.system != "Linux" or interpreter.machine not in SUPPORTED_MACHINES:
        machines = " and ".join(SUPPORTED_MACHINES)
        return (
            f"Stinter runs on Linux, on {machines}; this is {interpreter.system} on "
            f"{interpreter.machine}. On Windows, run it inside WSL2."
        )
    if interpreter.ref_debug:
        return DEBUG_REFUSAL
    return None
