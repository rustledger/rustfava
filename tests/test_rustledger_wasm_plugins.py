"""Running a ledger's WebAssembly plugins on the host.

The plugins here are written in the WebAssembly text format and return a canned
``PluginOutput``: what is under test is the host side (the sandbox, the ABI
handshake, the wire encoding of the input and the handling of the output), not
a plugin's own logic.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from typing import TYPE_CHECKING

import msgspec
import pytest
from wasmtime import wat2wasm

from rustfava.rustledger import wasm_plugins
from rustfava.rustledger.backend import get_engine
from rustfava.rustledger.loader import load_uncached
from rustfava.rustledger.wasm_plugins import directive_to_wire
from rustfava.rustledger.wasm_plugins import encode_input
from rustfava.rustledger.wasm_plugins import is_wasm_plugin
from rustfava.rustledger.wasm_plugins import run_wasm_plugins

if TYPE_CHECKING:
    from rustfava.helpers import BeancountError

RETURN_OUTPUT = (
    "(i64.or (i64.shl (i64.const 1024) (i64.const 32)) (i64.const {}))"
)


def _plugin(
    output: bytes = b"",
    *,
    abi: int | None = max(wasm_plugins.PLUGIN_ABI_VERSIONS),
    process: str | None = None,
    imports: str = "",
    export_process: bool = True,
) -> bytes:
    """A plugin that answers every input with ``output``."""
    data = "".join(f"\\{byte:02x}" for byte in output)
    body = process or RETURN_OUTPUT.format(len(output))
    process_func = (
        f'(func (export "process") (param i32 i32) (result i64) {body})'
        if export_process
        else ""
    )
    abi_func = (
        '(func (export "__rustledger_abi_version") (result i32)'
        f" (i32.const {abi}))"
        if abi is not None
        else ""
    )
    return bytes(
        wat2wasm(
            f"""(module
              {imports}
              (memory (export "memory") 4)
              (data (i32.const 1024) "{data}")
              (func (export "alloc") (param i32) (result i32) (i32.const 8192))
              {process_func}
              {abi_func})"""
        )
    )


def _output(
    count: int, errors: list[list[Any]], ops: list[Any] | None = None
) -> bytes:
    """A ``PluginOutput`` as rmp-serde writes it: [ops, errors]."""
    keep_all = [{"Keep": index} for index in range(count)]
    return msgspec.msgpack.encode([keep_all if ops is None else ops, errors])


ENTRIES: list[dict[str, Any]] = [
    {
        "type": "open",
        "date": "2020-01-01",
        "account": "Assets:Cash",
        "currencies": ["USD"],
        "booking": None,
        "meta": {"filename": "/ledger/main.bean", "lineno": 1, "hash": "h"},
    },
    {
        "type": "close",
        "date": "2020-12-31",
        "account": "Assets:Cash",
        "meta": {"filename": "<auto>", "lineno": 0, "hash": "h"},
    },
]


def _location(error: BeancountError) -> tuple[str, int]:
    """The file and line an error is reported at."""
    assert error.source is not None
    lineno = error.source["lineno"]
    assert isinstance(lineno, int)
    return str(error.source["filename"]), lineno


def _run(
    tmp_path: Path, wasm: bytes | None, name: str = "check.wasm"
) -> list[tuple[str, str, int]]:
    """Run one plugin next to a ledger at ``tmp_path`` and list its errors."""
    if wasm is not None:
        (tmp_path / name).write_bytes(wasm)
    errors = run_wasm_plugins(
        [
            {"name": "beancount.plugins.auto_accounts", "config": None},
            {"name": name, "config": "cfg"},
        ],
        ENTRIES,
        {},
        tmp_path / "main.bean",
    )
    return [(error.message, *_location(error)) for error in errors]


def test_is_wasm_plugin() -> None:
    assert is_wasm_plugin("plugins/check.wasm")
    assert is_wasm_plugin("CHECK.WASM")
    assert not is_wasm_plugin("beancount.plugins.auto_accounts")


def test_reports_what_the_plugin_reports(tmp_path: Path) -> None:
    output = _output(
        2,
        [
            ["located", "/ledger/tx.bean", 7, "error"],
            ["a warning, not located", None, None, "warning"],
        ],
    )
    main = str(tmp_path / "main.bean")
    assert _run(tmp_path, _plugin(output)) == [
        ("located", "/ledger/tx.bean", 7),
        ("a warning, not located", main, 0),
    ]
    # A second load uses the compiled module; a rebuilt plugin replaces it.
    assert len(_run(tmp_path, None)) == 2
    rebuilt = _plugin(_output(2, [["rebuilt", None, None, "error"]]))
    assert _run(tmp_path, rebuilt) == [("rebuilt", main, 0)]


@pytest.mark.parametrize("abi", sorted(wasm_plugins.PLUGIN_ABI_VERSIONS))
def test_plugins_of_every_known_abi_version_run(
    tmp_path: Path, abi: int
) -> None:
    assert _run(tmp_path, _plugin(_output(2, []), abi=abi)) == []


def test_changes_to_directives_are_refused(tmp_path: Path) -> None:
    for ops in (
        [{"Keep": 0}, {"Delete": 1}],
        [{"Keep": 0}],
        [{"Keep": 0}, {"Keep": 0}],
        [{"Keep": 0}, {"Keep": 1}, {"Insert": {"date": "2020-01-01"}}],
    ):
        ((message, _, _),) = _run(tmp_path, _plugin(_output(2, [], ops)))
        assert "changes the ledger's directives" in message


@pytest.mark.parametrize(
    ("wasm", "expected"),
    [
        (_plugin(abi=2), "it declares ABI v2, rustfava needs v3 or v4"),
        (_plugin(abi=None), "it declares no ABI version"),
        (_plugin(export_process=False), "it does not export `memory`"),
        (
            _plugin(imports='(import "env" "now" (func (result i64)))'),
            "it imports from the host (env.now)",
        ),
        (_plugin(process="(unreachable)"), "could not be run"),
        (_plugin(msgspec.msgpack.encode("no output")), "could not be run"),
        (_plugin(msgspec.msgpack.encode([[], [[]]])), "could not be run"),
        (b"not a module", "could not be run"),
    ],
)
def test_a_plugin_that_cannot_be_run(
    tmp_path: Path, wasm: bytes, expected: str
) -> None:
    ((message, filename, lineno),) = _run(tmp_path, wasm)
    assert message.startswith("WASM plugin 'check.wasm' could not be run: ")
    assert expected in message
    assert (filename, lineno) == (str(tmp_path / "main.bean"), 0)


def test_a_plugin_that_never_returns_runs_out_of_fuel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wasm_plugins, "_MAX_FUEL", 100_000)
    wasm = _plugin(process="(loop (br 0)) (i64.const 0)")
    ((message, _, _),) = _run(tmp_path, wasm)
    assert "could not be run" in message
    assert "fuel" in message


def test_a_missing_plugin_and_one_outside_the_ledger_folder(
    tmp_path: Path,
) -> None:
    ((message, _, _),) = _run(tmp_path, None, "missing.wasm")
    assert message.startswith("WASM plugin 'missing.wasm' could not be run: ")

    (tmp_path / "ledger").mkdir()
    (tmp_path / "outside.wasm").write_bytes(_plugin(_output(2, [])))
    errors = run_wasm_plugins(
        [{"name": "../outside.wasm"}], ENTRIES, {}, tmp_path / "ledger/m.bean"
    )
    assert [error.message for error in errors] == [
        "plugin path '../outside.wasm' is outside the ledger directory"
    ]


def test_directive_location() -> None:
    located, synthesized = map(directive_to_wire, ENTRIES)
    assert located == {
        "date": "2020-01-01",
        "filename": "/ledger/main.bean",
        "lineno": 1,
        "type": "open",
        "account": "Assets:Cash",
        "currencies": ["USD"],
        "booking": None,
        "metadata": [],
    }
    # An entry the engine made up has no place in a file.
    assert synthesized == {
        "date": "2020-12-31",
        "type": "close",
        "account": "Assets:Cash",
        "metadata": [],
    }


LEDGER = """\
option "title" "Plugin test"
option "operating_currency" "USD"
option "inferred_tolerance_default" "USD:0.01"
plugin "check.wasm" "the config"

2020-01-01 open Assets:Cash
2020-01-01 open Assets:Broker
2020-01-01 open Assets:Old
2020-01-01 open Equity:Open
2020-01-01 commodity ACME
  name: "Acme"
  active: TRUE
  ref-price: 12.50 USD

2020-01-02 ! "Payee" "narration" #tag ^link
  key: "value"
  Assets:Cash  100.00 USD
    posting-key: "pv"
  ! Equity:Open

2020-01-05 * "per-unit cost"
  Assets:Broker  2 ACME {10.00 USD, 2020-01-05, "lot"}
  Assets:Cash  -20.00 USD

2020-01-06 * "total cost"
  Assets:Broker  3 ACME {{33.00 USD}}
  Assets:Cash  -33.00 USD

2020-01-07 * "price"
  Assets:Broker  -1 ACME {10.00 USD} @ 12.00 USD
  Assets:Cash  12.00 USD
  Equity:Open

2020-01-09 balance Assets:Cash  59.00 ~ 0.50 USD
2020-01-10 note Assets:Cash "a note" #note-tag
2020-01-11 event "location" "Berlin"
2020-01-12 custom "budget" Assets:Cash "monthly" 100.00 USD 3 TRUE
2020-01-13 price ACME 13.00 USD
2020-01-14 query "q" "select account"
2020-01-15 document Assets:Cash "receipt.pdf"
2020-01-16 pad Assets:Old Equity:Open
2020-01-17 balance Assets:Old  7.00 USD
2020-01-18 close Assets:Old
"""


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    (tmp_path / "receipt.pdf").write_bytes(b"pdf")
    path = tmp_path / "main.bean"
    path.write_text(LEDGER, encoding="utf-8")
    return path


def test_encode_input_of_a_loaded_ledger(ledger: Path) -> None:
    result = get_engine().load_full(str(ledger), expand_pads=True)
    entries = result["entries"]
    directives, options, config = msgspec.msgpack.decode(
        encode_input(entries, result["options"], "the config")
    )

    assert config == "the config"
    assert options == [
        ["USD"],
        "Plugin test",
        ["Assets", "Liabilities", "Equity", "Income", "Expenses"],
        [["USD", "0.01"]],
        "0.5",
        False,
    ]

    assert len(directives) == len(entries)
    by_type: dict[str, list[dict[str, Any]]] = {}
    for directive in directives:
        assert directive["date"].startswith("2020-")
        by_type.setdefault(directive["type"], []).append(directive)
    assert sorted(by_type) == [
        "balance",
        "close",
        "commodity",
        "custom",
        "document",
        "event",
        "note",
        "open",
        "pad",
        "price",
        "query",
        "transaction",
    ]

    (commodity,) = by_type["commodity"]
    assert commodity["currency"] == "ACME"
    assert commodity["metadata"] == [
        ["active", ["bool", True]],
        ["name", ["string", "Acme"]],
        ["ref-price", ["amount", ["12.50", "USD"]]],
    ]

    flagged, per_unit, total, priced, padding = by_type["transaction"]
    assert Path(flagged["filename"]).samefile(ledger)
    assert flagged["lineno"] == 15
    assert flagged["flag"] == "!"
    assert (flagged["payee"], flagged["narration"]) == ("Payee", "narration")
    assert (flagged["tags"], flagged["links"]) == (["tag"], ["link"])
    assert flagged["metadata"] == [["key", ["string", "value"]]]
    assert flagged["postings"] == [
        [
            "Assets:Cash",
            ["100.00", "USD"],
            None,
            None,
            None,
            [["posting-key", ["string", "pv"]]],
            None,
        ],
        ["Equity:Open", ["-100.00", "USD"], None, None, "!", [], None],
    ]
    assert per_unit["postings"][0][2] == [
        ["per_unit", "10.00"],
        "USD",
        "2020-01-05",
        "lot",
        False,
    ]
    assert total["postings"][0][2][0] == [
        "per_unit_from_total",
        "11.00",
        "33.00",
    ]
    assert priced["postings"][0][3] == [False, ["12.00", "USD"], None, None]
    # The transaction that stands in for the pad has no place in the file.
    assert padding["flag"] == "P"
    assert "filename" not in padding

    asserted, _ = by_type["balance"]
    assert (
        asserted["account"],
        asserted["amount"],
        asserted["tolerance"],
    ) == (
        "Assets:Cash",
        ["59.00", "USD"],
        "0.50",
    )
    (note,) = by_type["note"]
    assert (note["comment"], note["tags"]) == ("a note", ["note-tag"])
    (event,) = by_type["event"]
    assert (event["event_type"], event["value"]) == ("location", "Berlin")
    (custom,) = by_type["custom"]
    assert custom["custom_type"] == "budget"
    assert custom["values"] == [
        ["account", "Assets:Cash"],
        ["string", "monthly"],
        ["amount", ["100.00", "USD"]],
        ["number", "3"],
        ["bool", True],
    ]
    (price,) = by_type["price"]
    assert (price["currency"], price["amount"]) == ("ACME", ["13.00", "USD"])
    (query,) = by_type["query"]
    assert (query["name"], query["query"]) == ("q", "select account")
    (document,) = by_type["document"]
    assert document["path"].endswith("receipt.pdf")
    (pad,) = by_type["pad"]
    assert (pad["account"], pad["source_account"]) == (
        "Assets:Old",
        "Equity:Open",
    )
    (close,) = by_type["close"]
    assert close["account"] == "Assets:Old"


def test_wire_values_the_example_ledger_does_not_have() -> None:
    posting: dict[str, Any] = {
        "account": "Assets:Broker",
        "units": None,
        "cost": {
            "number": {"type": "compound", "value": ["10", "5"]},
            "currency": None,
            "date": None,
            "label": None,
        },
        "price": None,
        "flag": None,
        "meta": {"nothing": None, "count": 3},
    }
    transaction = {
        "type": "transaction",
        "date": "2020-01-01",
        "flag": "*",
        "payee": None,
        "narration": None,
        "postings": [posting, {"account": "Assets:Cash", "cost": {}}],
        "meta": {"filename": "<string>", "lineno": 3},
    }
    wire = directive_to_wire(transaction)
    assert "filename" not in wire
    assert wire["narration"] == ""
    assert wire["postings"] == [
        [
            "Assets:Broker",
            None,
            [["compound", "10", "5"], None, None, None, False],
            None,
            None,
            [["count", ["string", "3"]], ["nothing", ["string", ""]]],
            None,
        ],
        [
            "Assets:Cash",
            None,
            [None, None, None, None, False],
            None,
            None,
            [],
            None,
        ],
    ]

    posting["cost"]["number"] = {"type": "total", "value": "50"}
    assert directive_to_wire(transaction)["postings"][0][2][0] == [
        "total",
        "50",
    ]

    custom = {
        "type": "custom",
        "date": "2020-01-01",
        "custom_type": "x",
        "values": [
            {"type": "date", "value": "2020-02-02"},
            {"type": "null", "value": None},
            {"type": "amount", "value": "not an amount"},
        ],
    }
    assert directive_to_wire(custom)["values"] == [
        ["date", "2020-02-02"],
        ["string", ""],
        ["string", "not an amount"],
    ]


def test_loading_a_ledger_runs_its_wasm_plugin(ledger: Path) -> None:
    # Without the plugin file the load says why the plugin was not run...
    _, errors, _ = load_uncached(str(ledger), is_encrypted=False)
    messages = [error.message for error in errors]
    assert any("'check.wasm' could not be run" in m for m in messages)
    # ...and no longer that the engine lacks a runtime for it.
    assert not any("wasm-plugins feature" in m for m in messages)

    count = len(
        get_engine().load_full(str(ledger), expand_pads=True)["entries"]
    )
    output = _output(
        count, [["Incomplete transaction", str(ledger), 15, "error"]]
    )
    (ledger.parent / "check.wasm").write_bytes(_plugin(output))

    _, errors, _ = load_uncached(str(ledger), is_encrypted=False)
    found = [
        _location(error)
        for error in errors
        if error.message == "Incomplete transaction"
    ]
    assert found == [(str(ledger), 15)]
    assert not any("could not be run" in error.message for error in errors)
    assert not any("changes the ledger" in error.message for error in errors)
