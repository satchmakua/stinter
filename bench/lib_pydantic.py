"""pydantic: one `TypeAdapter` validating every request's JSON, from every thread.

Run it as ``python bench/lib_pydantic.py <mode> <seconds> <threads>``:

- ``shared``: every thread validates through the module-level `ADAPTER`, as the request
  threads of a web server share one model's validator.
- ``perthread``: each thread builds its own `TypeAdapter` for the same model and validates
  through that.

In both modes each thread validates its own copy of the payload, so the validator is the
only thing the two modes share differently. A call is one payload validated: an order with
a customer, five lines and their products, nested three deep.

pydantic 2.14.4 with pydantic-core 2.50.5 (DESIGN.md §7.1).
"""

import json
import sys
import time

from pydantic import BaseModel, TypeAdapter

import _harness


class Product(BaseModel):
    """What an order line is for.

    Attributes:
        sku: The product's code.
        name: Its name.
        price: Its unit price.
    """

    sku: str
    name: str
    price: float


class Line(BaseModel):
    """One line of an order.

    Attributes:
        product: What was ordered.
        quantity: How many.
    """

    product: Product
    quantity: int


class Customer(BaseModel):
    """Who placed the order.

    Attributes:
        id: The customer's number.
        name: Their name.
        email: Their address.
    """

    id: int
    name: str
    email: str


class Order(BaseModel):
    """The payload every call validates.

    Attributes:
        id: The order's number.
        customer: Who placed it.
        lines: What was ordered.
        tags: Free-form labels.
    """

    id: int
    customer: Customer
    lines: list[Line]
    tags: list[str]


PAYLOAD = json.dumps(
    {
        "id": 1042,
        "customer": {"id": 7, "name": "Ada Byron", "email": "ada@example.org"},
        "lines": [
            {
                "product": {"sku": f"SKU-{n:04}", "name": f"Part {n}", "price": 2.5 * n},
                "quantity": n,
            }
            for n in range(1, 6)
        ],
        "tags": ["priority", "gift"],
    }
).encode()
"""The JSON every call validates; each thread validates its own copy of it."""

ADAPTER = TypeAdapter(Order)
"""The one validator every thread uses in ``shared`` mode."""


def validate_shared(seconds: float) -> tuple[int, float]:
    """Validate this thread's copy of the payload through `ADAPTER` for that many seconds.

    Args:
        seconds: How long to run.

    Returns:
        The number of payloads validated and the seconds they took.
    """
    payload = bytes(bytearray(PAYLOAD))
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            ADAPTER.validate_json(payload)
        calls += chunk
    return calls, clock() - start


def validate_own(seconds: float) -> tuple[int, float]:
    """Validate this thread's copy of the payload through its own adapter for that long.

    Args:
        seconds: How long to run.

    Returns:
        The number of payloads validated and the seconds they took.
    """
    payload = bytes(bytearray(PAYLOAD))
    adapter = TypeAdapter(Order)
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            adapter.validate_json(payload)
        calls += chunk
    return calls, clock() - start


if __name__ == "__main__":
    sys.exit(
        _harness.main(
            __doc__.splitlines()[0], {"shared": validate_shared, "perthread": validate_own}
        )
    )
