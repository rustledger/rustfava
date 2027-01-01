"""Entry filters."""

from __future__ import annotations

from abc import ABC
from abc import abstractmethod
from typing import TYPE_CHECKING


from rustfava.beans.account import get_entry_accounts
from rustfava.core.filter_parser import Match
from rustfava.core.filter_parser import parse_filter
from rustfava.helpers import RustfavaAPIError
from rustfava.util.date import InvalidDateRangeError
from rustfava.util.date_parser import parse_date
from rustfava.util.parsing import ParseError

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Sequence

    from rustfava.beans.abc import Directive
    from rustfava.beans.types import BeancountOptions
    from rustfava.core.fava_options import RustfavaOptions
    from rustfava.util.date import DateRange


class FilterError(RustfavaAPIError):
    """Filter exception."""


class TimeFilterParseError(FilterError):
    """Time filter parse error."""

    def __init__(self, value: str, err: Exception) -> None:
        super().__init__(f"Failed to parse date '{value}': {err!s}")


class AdvancedFilterParseError(FilterError):
    """Filter parse error."""

    def __init__(self, value: str, err: Exception) -> None:
        super().__init__(f"Failed to parse filter '{value}': {err!s}")


class EntryFilter(ABC):
    """Filters a list of entries."""

    @abstractmethod
    def apply(self, entries: Sequence[Directive]) -> Sequence[Directive]:
        """Filter a list of directives."""


def _has_component(account_name: str, component: str) -> bool:
    """Check if account name contains a specific component."""
    return component in account_name.split(":")


class TimeFilter(EntryFilter):
    """Filter by dates."""

    __slots__ = ("date_range",)

    date_range: DateRange

    def __init__(
        self,
        options: BeancountOptions,
        fava_options: RustfavaOptions,
        value: str,
    ) -> None:
        del options  # unused
        try:
            self.date_range = parse_date(value, fava_options.fiscal_year_end)
        except (ParseError, InvalidDateRangeError) as error:
            raise TimeFilterParseError(value, error) from error

    def apply(self, entries: Sequence[Directive]) -> Sequence[Directive]:
        """Filter and summarise the entries in the date range."""
        from rustfava.rustledger.backend import get_engine
        from rustfava.rustledger.types import directives_from_json
        from rustfava.rustledger.types import directives_to_json

        # Use native rustledger clamp_entries
        engine = get_engine()
        entries_json = directives_to_json(list(entries))
        result = engine.clamp_entries(
            entries_json,
            str(self.date_range.begin),
            str(self.date_range.end),
        )
        return directives_from_json(result.get("entries", []))


class AdvancedFilter(EntryFilter):
    """Filter by tags and links and keys."""

    __slots__ = ("_include",)

    def __init__(self, value: str) -> None:
        try:
            self._include = parse_filter(value)
        except ParseError as error:
            raise AdvancedFilterParseError(value, error) from error

    def apply(self, entries: Sequence[Directive]) -> Sequence[Directive]:
        """Filter the entries matching the filter expression."""
        include = self._include
        return [entry for entry in entries if include(entry)]


class AccountFilter(EntryFilter):
    """Filter by account.

    The filter string can either be a regular expression or a parent account.
    """

    __slots__ = ("_match", "_value")

    def __init__(self, value: str) -> None:
        self._value = value
        self._match = Match(value)

    def apply(self, entries: Sequence[Directive]) -> Sequence[Directive]:
        """Filter the entries with a posting to a matching account."""
        value = self._value
        if not value:
            return entries
        match = self._match
        return [
            entry
            for entry in entries
            if any(
                _has_component(name, value) or match(name)
                for name in get_entry_accounts(entry)
            )
        ]
