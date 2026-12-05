"""Stinter names the shared objects whose reference counts threads fight over.

Run a threaded program on free-threaded CPython under Stinter and it reports each
contended object, the lines that touch it, and what fixing it is worth. Use it from
the command line: ``python3.15t -m stinter --help``.
"""

from importlib.metadata import version

__version__ = version("stinter")
"""The installed Stinter version, as the wheel's metadata states it."""
