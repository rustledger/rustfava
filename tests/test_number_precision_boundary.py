"""Number-precision at the JSON boundary (Layer 2 of the correctness plan).

The JSON API serialises every ``Decimal`` as a **string** (``core/charts.py``
encodes with ``msgspec``, as upstream Fava does since its msgspec refactor), so
the wire carries full precision: a consumer reads the exact ledger value from
the string, and custom/budget amounts do not leak as ``float`` (R8).

The frontend's ``decimal`` validator parses these strings to JS numbers, which
narrows to float64 on read; it renders through ``Intl.NumberFormat`` at display
precision, so typical values are unaffected in the UI.

Until the sync with Fava's msgspec serialisation, rustfava emitted exact
number *literals* through ``simplejson``. Both carry full precision; the string
form is the one the shared frontend now expects.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from rustfava.core.charts import dumps
from rustfava.core.charts import loads


def _wire_value(value: Decimal) -> Decimal:
    """The exact Decimal a consumer recovers from the wire."""
    wire = loads(dumps({"n": value}))
    assert isinstance(wire, dict)
    return Decimal(wire["n"])


# A spread of real-ledger and adversarial magnitudes: 2dp fiat, 8dp crypto,
# division results (conversions / unrealized %), large magnitudes, and values
# well beyond float64's ~16 significant digits.
VALUES = [
    "0",
    "100.00",
    "-1234.56",
    "0.00801",
    "0.12345678",  # 8dp crypto
    "12345678.12345678",  # 16 significant digits
    "88.571428571428571428571429",  # 26 sig digits (e.g. 620/7)
    "123456789012.123456",  # 18 significant digits
    "9999999999999999.01",  # would round to 1e16 as a float
]


@pytest.mark.parametrize("literal", VALUES)
def test_values_cross_the_wire_exactly(literal: str) -> None:
    """Every value survives the wire exactly, at any precision."""
    value = Decimal(literal)
    assert _wire_value(value) == value


def test_api_numbers_are_json_strings() -> None:
    """Decimals must serialise as JSON strings, keeping their exact digits.

    A switch to another encoding must update this test (and the frontend's
    ``decimal`` validator), so the wire-format contract can't change silently.
    """
    wire = dumps({"n": Decimal("100.00")})
    assert '"n":"100.00"' in wire  # trailing zeros kept, not a float
