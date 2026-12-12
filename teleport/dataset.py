"""Deterministic synthetic sales dataset, generated server-side.

Rows are ``{id, region, product, units, price_cents, ts}`` dicts.
Generation is seeded, so a given (size, seed) always produces the same
rows — benchmarks and tests can rely on exact values.

The server hands teleported functions a frozen view (see
:func:`freeze_rows`): the sandbox rejects mutation of frozen
containers, so one client's function cannot corrupt the dataset for
the next.
"""

from __future__ import annotations

import random
from typing import List

__all__ = [
    "REGIONS",
    "PRODUCTS",
    "SIZES",
    "FIELDS",
    "FrozenDict",
    "FrozenList",
    "generate_rows",
    "freeze_rows",
    "dataset_metadata",
]

REGIONS = ["north", "south", "east", "west", "central"]
# product -> base price in cents
PRODUCTS = {
    "widget": 1299,
    "gadget": 4999,
    "gizmo": 2599,
    "doohickey": 799,
    "thingamajig": 9999,
    "whatsit": 349,
}
FIELDS = ["id", "region", "product", "units", "price_cents", "ts"]
SIZES = (1_000, 10_000, 100_000)

_BASE_TS = 1_700_000_000  # 2023-11-14T22:13:20Z
_TS_SPAN = 365 * 24 * 3600  # one year of sales


class FrozenDict(dict):
    """A dict the sandbox treats as read-only (dataset rows)."""

    _teleport_frozen = True

    def _blocked(self, *args, **kwargs):
        raise TypeError("dataset rows are read-only")

    __setitem__ = _blocked
    __delitem__ = _blocked
    clear = _blocked
    pop = _blocked
    popitem = _blocked
    setdefault = _blocked
    update = _blocked


class FrozenList(list):
    """A list the sandbox treats as read-only (the dataset itself)."""

    _teleport_frozen = True

    def _blocked(self, *args, **kwargs):
        raise TypeError("dataset is read-only")

    __setitem__ = _blocked
    __delitem__ = _blocked
    __iadd__ = _blocked
    __imul__ = _blocked
    append = _blocked
    clear = _blocked
    extend = _blocked
    insert = _blocked
    pop = _blocked
    remove = _blocked
    reverse = _blocked
    sort = _blocked


def generate_rows(size: int, seed: int = 42) -> List[dict]:
    """Generate ``size`` deterministic sales rows.

    ``size`` is normally one of :data:`SIZES` (1k/10k/100k); any
    positive int works, which keeps tests fast.
    """
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise ValueError("size must be a positive int")
    rng = random.Random(seed)
    product_names = sorted(PRODUCTS)
    rows = []
    for i in range(size):
        product = product_names[rng.randrange(len(product_names))]
        base_price = PRODUCTS[product]
        # +/- 20% price variation, in whole cents.
        price_cents = base_price + rng.randint(-base_price // 5, base_price // 5)
        rows.append(
            {
                "id": i + 1,
                "region": REGIONS[rng.randrange(len(REGIONS))],
                "product": product,
                "units": rng.randint(1, 50),
                "price_cents": price_cents,
                "ts": _BASE_TS + rng.randrange(_TS_SPAN),
            }
        )
    return rows


def freeze_rows(rows: List[dict]) -> FrozenList:
    """Wrap rows in frozen containers for handing to the sandbox."""
    return FrozenList(FrozenDict(row) for row in rows)


def dataset_metadata(rows: List[dict], seed: int) -> dict:
    """Metadata sent in HELLO_ACK — shape only, never the data itself."""
    return {
        "rows": len(rows),
        "fields": list(FIELDS),
        "regions": list(REGIONS),
        "products": sorted(PRODUCTS),
        "seed": seed,
    }
