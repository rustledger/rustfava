"""Exceptions and module base class."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from rustfava.beans.abc import Directive
    from rustfava.beans.abc import Meta


@dataclass(frozen=True, slots=True)
class BeancountError:
    """Dataclass for a Beancount-style error."""

    source: Meta | None
    message: str
    entry: Directive | None = None


class RustfavaAPIError(Exception):
    """Fava's base exception class."""

    def __init__(self, message: str | None = None) -> None:
        super().__init__()
        self.message = message if message is not None else self.__doc__ or ""

    def __str__(self) -> str:
        return self.message
