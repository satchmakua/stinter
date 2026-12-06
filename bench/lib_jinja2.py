"""Jinja2: one `Environment` and compiled `Template` rendering every page, from every thread.

Run it as ``python bench/lib_jinja2.py <mode> <seconds> <threads>``:

- ``shared``: every thread renders the module-level `TEMPLATE`, compiled once by the
  module-level `ENVIRONMENT` with autoescaping on, as a web application's request threads
  do.
- ``perthread``: each thread builds its own environment and compiles its own copy of the
  template.

In both modes each thread renders its own copy of the page's data. A call is one page
rendered: a title, a list of twelve products with escaped names and formatted prices, and a
footer, through a filter, a loop and a macro.

Jinja2 3.1.6 with MarkupSafe 3.0.4 (DESIGN.md §7.1).
"""

import copy
import sys
import time

import jinja2

import _harness

SOURCE = """\
{% macro price(value) %}{{ "%.2f"|format(value) }} EUR{% endmacro %}
<html><head><title>{{ title|e }}</title></head><body>
<h1>{{ title }}</h1>
<ul>
{% for item in items %}  <li class="{{ loop.cycle('odd', 'even') }}">{{ item.name }}: {{ price(item.price) }}</li>
{% endfor %}</ul>
<p>{{ items|length }} products, {{ items|sum(attribute='price')|round(2) }} EUR in all.</p>
</body></html>
"""
"""The page every call renders."""

CONTEXT = {
    "title": "Spare parts & <fittings>",
    "items": [{"name": f"Part <{n}> & co", "price": 2.5 * n} for n in range(1, 13)],
}
"""The data every call renders; each thread renders its own deep copy of it."""

ENVIRONMENT = jinja2.Environment(autoescape=True)
"""The one environment every thread uses in ``shared`` mode."""

TEMPLATE = ENVIRONMENT.from_string(SOURCE)
"""The one compiled template every thread renders in ``shared`` mode."""


def render_shared(seconds: float) -> tuple[int, float]:
    """Render `TEMPLATE` with this thread's copy of the data for about that many seconds.

    Args:
        seconds: How long to run.

    Returns:
        The number of pages rendered and the seconds they took.
    """
    context = copy.deepcopy(CONTEXT)
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            TEMPLATE.render(context)
        calls += chunk
    return calls, clock() - start


def render_own(seconds: float) -> tuple[int, float]:
    """Render this thread's own template with its own copy of the data for that long.

    Args:
        seconds: How long to run.

    Returns:
        The number of pages rendered and the seconds they took.
    """
    context = copy.deepcopy(CONTEXT)
    template = jinja2.Environment(autoescape=True).from_string(SOURCE)
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            template.render(context)
        calls += chunk
    return calls, clock() - start


if __name__ == "__main__":
    sys.exit(
        _harness.main(__doc__.splitlines()[0], {"shared": render_shared, "perthread": render_own})
    )
