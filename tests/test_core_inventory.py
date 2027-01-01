from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from rustfava.beans import create
from rustfava.core.inventory import _Amount
from rustfava.core.inventory import _Cost
from rustfava.core.inventory import _Position
from rustfava.core.inventory import CounterInventory
from rustfava.core.inventory import SimpleCounterInventory


def test_no_iter_possible() -> None:
    inv = CounterInventory()
    assert inv.is_empty()
    with pytest.raises(NotImplementedError):
        iter(inv)
    simple_inv = SimpleCounterInventory()
    assert simple_inv.is_empty()
    with pytest.raises(NotImplementedError):
        iter(simple_inv)


def test_add() -> None:
    inv = CounterInventory()
    key = ("KEY", None)
    inv.add(key, Decimal(10))
    assert len(inv) == 1
    inv.add(key, Decimal(-10))
    assert inv.is_empty()


def test_add_amount() -> None:
    inv = CounterInventory()
    inv.add_amount(create.amount("10 USD"))
    inv.add_amount(create.amount("30 USD"))
    assert len(inv) == 1
    inv.add_amount(create.amount("-40 USD"))
    assert inv.is_empty()

    inv.add_amount(create.amount("10 USD"))
    inv.add_amount(create.amount("20 CAD"))
    inv.add_amount(create.amount("10 USD"))
    assert len(inv) == 2
    inv.add_amount(create.amount("-20 CAD"))
    assert len(inv) == 1


def test_add_inventory() -> None:
    inv = CounterInventory()
    inv2 = CounterInventory()
    inv3 = CounterInventory()
    inv.add_amount(create.amount("10 USD"))
    inv2.add_amount(create.amount("30 USD"))
    inv3.add_amount(create.amount("-40 USD"))
    inv.add_inventory(inv2)
    assert inv.to_strings() == ["40 USD"]
    assert len(inv) == 1
    inv.add_inventory(inv3)
    assert inv.is_empty()
    inv = CounterInventory()
    inv.add_inventory(inv2)
    assert len(inv) == 1


def test_position_struct() -> None:
    """Positions are copied into structs for serialisation."""
    assert _Position.from_position(None) is None

    cost = create.cost(Decimal(10), "USD", dt.date(2022, 1, 1))
    pos = create.position(create.amount("1 COM"), cost)
    assert _Position.from_position(pos) == _Position(
        _Amount(Decimal(1), "COM"),
        _Cost(Decimal(10), "USD", dt.date(2022, 1, 1), None),
    )
