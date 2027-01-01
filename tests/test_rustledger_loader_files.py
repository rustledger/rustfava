"""What the loader adds to a file load that the engine leaves out.

The engine loads a file from inside a sandbox that holds the ledger's folder
and nothing else, and on that path it does not hand over everything it knows.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from textwrap import dedent
from typing import Any
from typing import TYPE_CHECKING

import pytest

from rustfava.beans.abc import Balance
from rustfava.beans.abc import Document
from rustfava.beans.abc import Transaction
from rustfava.beans.funcs import hash_entry
from rustfava.core import RustfavaLedger
from rustfava.plugins.link_documents import link_documents
from rustfava.rustledger.loader import _attach_missing_balance_diffs
from rustfava.rustledger.loader import _resolve_document_paths
from rustfava.rustledger.loader import _without_found_documents
from rustfava.rustledger.loader import load_uncached

if TYPE_CHECKING:
    from pathlib import Path

needs_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="creating a symlink needs privileges"
)


def test_failed_balances_carry_their_difference(tmp_path: Path) -> None:
    """A balance that failed is marked by its difference (rustfava #344)."""
    ledger = tmp_path / "main.bean"
    ledger.write_text(
        dedent("""\
        option "operating_currency" "EUR"
        2020-01-01 open Assets:Bank
        2020-01-01 open Assets:Bank:Savings
        2020-01-01 open Assets:Padded
        2020-01-01 open Equity:Open

        2020-01-02 * "in"
          Assets:Bank          100.00 EUR
          Assets:Bank:Savings   50.00 EUR
          Equity:Open

        2020-01-03 * "on the day of the assertion, so after it"
          Assets:Bank            1.00 EUR
          Equity:Open

        2020-01-03 balance Assets:Bank          999.00 EUR
        2020-01-03 balance Assets:Bank:Savings   50.00 EUR
        2020-01-05 balance Assets:Bank          100.00 ~ 10.00 EUR

        2020-01-06 pad Assets:Padded Equity:Open
        2020-01-07 balance Assets:Padded          7.00 EUR
        """),
        encoding="utf-8",
    )
    entries, errors, _ = load_uncached(str(ledger), is_encrypted=False)

    assert sorted(error.message.split(" for ")[0] for error in errors) == [
        "Balance exceeds explicit tolerance",
        "Balance failed",
    ]
    differences = {
        (str(entry.date), entry.account): entry.diff_amount
        for entry in entries
        if isinstance(entry, Balance)
    }
    assert {
        key: None if diff is None else (diff.number, diff.currency)
        for key, diff in differences.items()
    } == {
        # The account and its sub-account held 150 before that day.
        ("2020-01-03", "Assets:Bank"): (Decimal("-849.00"), "EUR"),
        ("2020-01-03", "Assets:Bank:Savings"): None,
        ("2020-01-05", "Assets:Bank"): (Decimal("51.00"), "EUR"),
        ("2020-01-07", "Assets:Padded"): None,
    }


def test_balance_differences_are_only_filled_in_where_missing() -> None:
    def balance(line: int, diff: dict[str, str] | None) -> dict[str, Any]:
        return {
            "type": "balance",
            "date": "2020-01-03",
            "account": "Assets:Bank",
            "amount": {"number": "10", "currency": "EUR"},
            "diff": diff,
            "meta": {"filename": "main.bean", "lineno": line},
        }

    given = {"number": "-1", "currency": "EUR"}
    entries = [
        {
            "type": "transaction",
            "date": "2020-01-02",
            "postings": [
                {"account": "Assets:Bank", "units": None},
                {
                    "account": "Assets:Banking",
                    "units": {"number": "5", "currency": "EUR"},
                },
                {
                    "account": "Assets:Bank",
                    "units": {"number": "5", "currency": "USD"},
                },
                {
                    "account": "Assets:Bank",
                    "units": {"number": "4", "currency": "EUR"},
                },
            ],
        },
        balance(3, None),
        balance(4, given),
        balance(5, None),
    ]
    errors = [
        {"code": "E2001", "filename": "main.bean", "line": line}
        for line in (3, 4)
    ]

    _attach_missing_balance_diffs(entries, [{"code": "E1001"}])
    assert [entry.get("diff") for entry in entries[1:]] == [None, given, None]

    _attach_missing_balance_diffs(entries, errors)
    assert [entry.get("diff") for entry in entries[1:]] == [
        {"number": "-6", "currency": "EUR"},
        given,
        None,
    ]


@pytest.fixture
def linked_documents(tmp_path: Path) -> Path:
    """A ledger whose documents folder is a symlink out of its own folder."""
    library = tmp_path / "library"
    library.mkdir()
    (library / "invoice.pdf").write_bytes(b"pdf")
    (library / "other.pdf").write_bytes(b"pdf")
    folder = tmp_path / "ledger"
    (folder / "2026").mkdir(parents=True)
    (folder / "Docs").symlink_to(library, target_is_directory=True)
    absolute = folder / "Docs" / "invoice.pdf"
    (folder / "main.bean").write_text(
        dedent(f"""\
        option "operating_currency" "USD"
        2026-01-01 open Assets:AR
        2026-01-01 open Income:Sales
        include "2026/nov.bean"

        2026-11-05 * "absolute, through the symlink"
          document: "{absolute}"
          Assets:AR      10 USD
          Income:Sales

        2026-11-05 document Assets:AR "{absolute}"
        2026-11-08 document Assets:AR "{folder / "Docs" / "missing.pdf"}"
        """),
        encoding="utf-8",
    )
    (folder / "2026" / "nov.bean").write_text(
        dedent("""\
        2026-11-06 * "relative to the file it is written in"
          document: "../Docs/other.pdf"
          Assets:AR      20 USD
          Income:Sales

        2026-11-06 document Assets:AR "../Docs/other.pdf"

        2026-11-07 * "only the file's name"
          document: "invoice.pdf"
          Assets:AR      30 USD
          Income:Sales
        """),
        encoding="utf-8",
    )
    return folder / "main.bean"


@needs_symlinks
def test_documents_outside_the_sandbox_are_not_missing(
    linked_documents: Path,
) -> None:
    """Only the document that really is missing is reported (#346)."""
    _, errors, _ = load_uncached(str(linked_documents), is_encrypted=False)
    assert [error.message.rsplit("/", 1)[-1] for error in errors] == [
        "missing.pdf"
    ]


@needs_symlinks
def test_statement_of_a_document_behind_a_symlink(
    linked_documents: Path,
) -> None:
    """The metadata and the directive name one file, however spelled (#346)."""
    ledger = RustfavaLedger(str(linked_documents))
    library = linked_documents.parent.parent / "library"
    found = {
        entry.narration: ledger.statement_path(hash_entry(entry), "document")
        for entry in ledger.all_entries_by_type.Transaction
    }
    assert {
        narration: (library / path.rsplit("/", 1)[-1]).samefile(path)
        and path.rsplit("/", 1)[-1]
        for narration, path in found.items()
    } == {
        "absolute, through the symlink": "invoice.pdf",
        "relative to the file it is written in": "other.pdf",
        "only the file's name": "invoice.pdf",
    }


@needs_symlinks
def test_link_documents_behind_a_symlink(linked_documents: Path) -> None:
    entries, _, _ = load_uncached(str(linked_documents), is_encrypted=False)
    linked, errors = link_documents(entries, None)
    assert [error.message for error in errors] == []
    # Every transaction is linked to its document, whichever way it names it.
    assert {
        entry.narration: sorted(entry.links)
        for entry in linked
        if isinstance(entry, Transaction)
    } == {
        "absolute, through the symlink": ["dok-2026-11-05"],
        "relative to the file it is written in": ["dok-2026-11-06"],
        "only the file's name": ["dok-2026-11-07"],
    }
    assert {
        entry.filename.rsplit("/", 1)[-1]: sorted(entry.links or ())
        for entry in linked
        if isinstance(entry, Document)
    } == {
        "invoice.pdf": ["dok-2026-11-05", "dok-2026-11-07"],
        "other.pdf": ["dok-2026-11-06"],
        "missing.pdf": [],
    }


def test_relative_document_paths_are_made_absolute(tmp_path: Path) -> None:
    def document(path: str, source: str) -> dict[str, Any]:
        return {
            "type": "document",
            "path": path,
            "meta": {"filename": source, "lineno": 1},
        }

    source = str(tmp_path / "2026" / "nov.bean")
    absolute = str(tmp_path / "docs" / "a.pdf")
    entries = [
        document("../docs/a.pdf", source),
        document(absolute, source),
        # An entry that is in no file has nothing to be relative to.
        document("a.pdf", "<string>"),
        {"type": "note", "meta": {"filename": source, "lineno": 2}},
    ]
    _resolve_document_paths(entries)
    assert [entry.get("path") for entry in entries] == [
        absolute,
        absolute,
        "a.pdf",
        None,
    ]


def test_document_errors_without_a_document_to_check(tmp_path: Path) -> None:
    (tmp_path / "here.pdf").write_bytes(b"pdf")
    main = str(tmp_path / "main.bean")

    def missing(line: int) -> dict[str, Any]:
        return {"code": "E8001", "filename": main, "line": line}

    def document(line: int, path: str) -> dict[str, Any]:
        return {
            "type": "document",
            "path": path,
            "meta": {"filename": main, "lineno": line},
        }

    other = {"code": "E2001", "filename": main, "line": 1}
    entries = [
        document(1, "here.pdf"),
        document(2, "gone.pdf"),
        document(4, str(tmp_path / "here.pdf")),
    ]
    # A relative path is relative to the file the directive is in; an error
    # that is not at a `document` directive is none of this function's.
    assert _without_found_documents(
        [other, missing(1), missing(2), missing(3), missing(4)], entries
    ) == [other, missing(2), missing(3)]
    assert _without_found_documents([other], entries) == [other]
