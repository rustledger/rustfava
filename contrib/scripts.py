#!/usr/bin/env python3
"""Various utilities."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from click import group
from click import UsageError

# Optional imports for BQL grammar generation
# These are only needed for the generate_bql_grammar_json command
_HAS_BEANQUERY = False
OPTIONS_DEFAULTS = None
KEYWORDS: set[str] = set()
connect = None
query_compile = None
try:
    from beancount.parser.options import OPTIONS_DEFAULTS  # type: ignore[assignment]
    from beanquery import connect  # type: ignore[import-not-found,no-redef]
    from beanquery import query_compile  # type: ignore[no-redef]
    from beanquery.parser.parser import KEYWORDS  # type: ignore[import-not-found,no-redef]
    _HAS_BEANQUERY = True
except ImportError:
    pass

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Iterable

BASE_PATH = Path(__file__).parent.parent
RUSTFAVA_PATH = BASE_PATH / "src" / "rustfava"


@group()
def cli() -> None:
    """Various utilities."""


def _env_to_list(
    attributes: dict[str, str | tuple[str, str]],
) -> Iterable[str]:
    for name in attributes:
        yield name[0] if isinstance(name, tuple) else name


@cli.command()
def generate_bql_grammar_json() -> None:
    """Generate a JSON file with BQL grammar attributes.

    The online code editor needs to have the list of available columns,
    functions, and keywords for syntax highlighting and completion.

    Should be run whenever the BQL changes.

    Requires beanquery to be installed.
    """
    if not _HAS_BEANQUERY:
        raise UsageError(
            "beanquery is required for this command. Install with: pip install beanquery"
        )

    assert connect is not None
    assert query_compile is not None
    tables = connect(
        "beancount:", entries=[], options=OPTIONS_DEFAULTS, errors=[]
    ).tables
    columns = {column for table in tables.values() for column in table.columns}
    data = {
        "columns": sorted(columns),
        "functions": sorted(query_compile.FUNCTIONS.keys()),
        "keywords": sorted({kw.lower() for kw in KEYWORDS}),
    }
    path = BASE_PATH / "frontend" / "src" / "codemirror" / "bql-grammar.ts"
    path.write_text("export default " + json.dumps(data, indent="  "))


if __name__ == "__main__":
    cli()
