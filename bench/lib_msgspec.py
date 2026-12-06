"""msgspec: one JSON `Decoder` decoding every message into `Struct` types, from every thread.

Run it as ``python bench/lib_msgspec.py <mode> <seconds> <threads>``:

- ``shared``: every thread decodes through the module-level `DECODER`, created once for the
  message type and reused for every message, as msgspec's documentation advises.
- ``perthread``: each thread creates its own `Decoder` for the same type.

In both modes each thread decodes its own copy of the message, and the `Struct` types are
module-level in both, as they are in any program. A call is one message decoded: an order
with a customer, five lines and their products, nested three deep.

msgspec 0.23.0 (DESIGN.md §7.1).
"""

import json
import sys
import time

import msgspec

import _harness


class Product(msgspec.Struct):
    """What an order line is for.

    Attributes:
        sku: The product's code.
        name: Its name.
        price: Its unit price.
    """

    sku: str
    name: str
    price: float


class Line(msgspec.Struct):
    """One line of an order.

    Attributes:
        product: What was ordered.
        quantity: How many.
    """

    product: Product
    quantity: int


class Customer(msgspec.Struct):
    """Who placed the order.

    Attributes:
        id: The customer's number.
        name: Their name.
        email: Their address.
    """

    id: int
    name: str
    email: str


class Order(msgspec.Struct):
    """The message every call decodes.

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


MESSAGE = json.dumps(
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
"""The JSON every call decodes; each thread decodes its own copy of it."""

DECODER = msgspec.json.Decoder(Order)
"""The one decoder every thread uses in ``shared`` mode."""


def decode_shared(seconds: float) -> tuple[int, float]:
    """Decode this thread's copy of the message through `DECODER` for that many seconds.

    Args:
        seconds: How long to run.

    Returns:
        The number of messages decoded and the seconds they took.
    """
    message = bytes(bytearray(MESSAGE))
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            DECODER.decode(message)
        calls += chunk
    return calls, clock() - start


def decode_own(seconds: float) -> tuple[int, float]:
    """Decode this thread's copy of the message through its own decoder for that long.

    Args:
        seconds: How long to run.

    Returns:
        The number of messages decoded and the seconds they took.
    """
    message = bytes(bytearray(MESSAGE))
    decoder = msgspec.json.Decoder(Order)
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            decoder.decode(message)
        calls += chunk
    return calls, clock() - start


if __name__ == "__main__":
    sys.exit(
        _harness.main(__doc__.splitlines()[0], {"shared": decode_shared, "perthread": decode_own})
    )
