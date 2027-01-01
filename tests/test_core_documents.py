from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from rustfava.beans import create
from rustfava.core.documents import filepath_in_document_folder
from rustfava.core.documents import is_document_or_import_file
from rustfava.core.documents import resolved_document_path
from rustfava.core.group_entries import group_entries_by_type
from rustfava.helpers import RustfavaAPIError

if TYPE_CHECKING:  # pragma: no cover
    from rustfava.core import RustfavaLedger


def test_is_document_or_import_file(
    example_ledger: RustfavaLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = str(Path(__file__))
    monkeypatch.setattr(example_ledger.fava_options, "import_dirs", ["/test/"])
    monkeypatch.setattr(
        example_ledger,
        "all_entries_by_type",
        group_entries_by_type(
            [create.document({}, dt.date(2022, 1, 1), "Assets", path)]
        ),
    )
    assert not is_document_or_import_file("/asdfasdf", example_ledger)
    assert not is_document_or_import_file("/test/../../err", example_ledger)
    assert is_document_or_import_file(path, example_ledger)
    assert is_document_or_import_file("/test/err/../err", example_ledger)
    assert is_document_or_import_file("/test/err/../err", example_ledger)
    assert not is_document_or_import_file("/test_private/err", example_ledger)
    assert not is_document_or_import_file("/test.bak/err", example_ledger)


def test_filepath_in_documents_folder(
    example_ledger: RustfavaLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(example_ledger.options, "documents", ["/test"])  # ty:ignore[invalid-argument-type]

    def _join(start: str, *args: str) -> Path:
        return Path(start).joinpath(*args).resolve()

    assert filepath_in_document_folder(
        "/test",
        "Assets:US:BofA:Checking",
        "filename",
        example_ledger,
    ) == _join("/test", "Assets", "US", "BofA", "Checking", "filename")
    assert filepath_in_document_folder(
        "/test",
        "Assets:US:BofA:Checking",
        "file/name",
        example_ledger,
    ) == _join("/test", "Assets", "US", "BofA", "Checking", "file name")
    assert filepath_in_document_folder(
        "/test",
        "Assets:US:BofA:Checking",
        "/../file/name",
        example_ledger,
    ) == _join("/test", "Assets", "US", "BofA", "Checking", " .. file name")
    with pytest.raises(RustfavaAPIError):
        filepath_in_document_folder(
            "/test",
            "notanaccount",
            "filename",
            example_ledger,
        )
    with pytest.raises(RustfavaAPIError):
        filepath_in_document_folder(
            "/notadocumentsfolder",
            "Assets:US:BofA:Checking",
            "filename",
            example_ledger,
        )


def test_resolved_document_path(tmp_path: Path) -> None:
    date = dt.date(2026, 1, 1)
    source: dict[str, str | int] = {
        "filename": str(tmp_path / "2026" / "jan.bean"),
        "lineno": 1,
    }
    expected = (tmp_path / "docs" / "a.pdf").resolve()

    # A relative path is relative to the file the directive is written in.
    relative = create.document(source, date, "Assets:Cash", "../docs/a.pdf")
    assert resolved_document_path(relative) == expected
    absolute = create.document(source, date, "Assets:Cash", str(expected))
    assert resolved_document_path(absolute) == expected

    # An entry that is in no file has only the working directory to go by.
    nowhere: dict[str, str | int] = {"filename": "<string>", "lineno": 1}
    loose = create.document(nowhere, date, "Assets:Cash", "a.pdf")
    assert resolved_document_path(loose) == Path("a.pdf").resolve()
