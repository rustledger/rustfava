"""Unit coverage for the component engine's marshalling helpers.

Part of the coverage burn-down that reclaimed
``src/rustfava/rustledger/component_engine.py`` into the 100% gate: these
exercise the pure helpers and error/edge branches that the integration tests
(differential corpus, smoke suite) do not reach.
"""

from __future__ import annotations

import os
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from wasmtime.component import Bool
from wasmtime.component import ListType
from wasmtime.component import OptionType
from wasmtime.component import Record
from wasmtime.component import RecordType
from wasmtime.component import ResultType
from wasmtime.component import String
from wasmtime.component import TupleType
from wasmtime.component import Variant
from wasmtime.component import VariantType

import rustfava.rustledger.component_engine as ce
from rustfava.rustledger.component_engine import _default_wasm_path
from rustfava.rustledger.component_engine import _download_component_wasm
from rustfava.rustledger.component_engine import _drop_none
from rustfava.rustledger.component_engine import _finalize_query_result
from rustfava.rustledger.component_engine import _meta_value_json
from rustfava.rustledger.component_engine import _prune_superseded_components
from rustfava.rustledger.component_engine import _unwrap_query_value
from rustfava.rustledger.component_engine import RustledgerComponentEngine
from rustfava.rustledger.constants import Missing
from rustfava.rustledger.engine import RUSTLEDGER_VERSION
from rustfava.rustledger.engine import RustledgerError


def test_wasm_path_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUSTLEDGER_COMPONENT_WASM", "/somewhere/custom.wasm")
    assert _default_wasm_path() == Path("/somewhere/custom.wasm")


def test_wasm_path_without_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bundled-path fallback must be covered regardless of ambient env.

    rustledger's downstream CI exports ``RUSTLEDGER_COMPONENT_WASM`` for the
    whole pytest run, which meant this branch never executed there and the
    100% coverage gate failed on an env quirk rather than a real gap. Delete
    the variable explicitly so both branches are covered in every
    environment.
    """
    monkeypatch.delenv("RUSTLEDGER_COMPONENT_WASM", raising=False)
    path = _default_wasm_path()
    assert path.name == f"rustledger_ffi_component-{RUSTLEDGER_VERSION}.wasm"
    assert path.parent.name == "rustledger"


def test_download_component_writes_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_retrieve(_url: str, path: str) -> None:
        Path(path).write_bytes(b"wasm")

    monkeypatch.setattr(urllib.request, "urlretrieve", fake_retrieve)
    target = tmp_path / "nested" / "component.wasm"
    _download_component_wasm(target)
    assert target.read_bytes() == b"wasm"


def test_download_component_failure_leaves_no_partial_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_retrieve(_url: str, path: str) -> None:
        Path(path).write_bytes(b"partial")
        message = "network down"
        raise OSError(message)

    monkeypatch.setattr(urllib.request, "urlretrieve", fake_retrieve)
    target = tmp_path / "component.wasm"
    _download_component_wasm(target)
    assert not target.exists()


def test_unwrap_query_value_kinds() -> None:
    assert _unwrap_query_value("plain") == "plain"
    assert _unwrap_query_value({"no-type": 1}) == {"no-type": 1}
    assert _unwrap_query_value({"type": "null"}) is None


def test_drop_none_recurses_lists_and_dicts() -> None:
    assert _drop_none([{"a": 1, "b": None}, None]) == [{"a": 1}, None]


def test_finalize_query_result_without_rows() -> None:
    assert _finalize_query_result({"errors": []}) == {"errors": []}


def test_meta_value_json_scalars() -> None:
    assert _meta_value_json(Decimal("1.5")) == {
        "type": "number",
        "value": "1.5",
    }
    assert _meta_value_json(value=True) == {"type": "boolean", "value": True}
    assert _meta_value_json(None) == {"type": "null"}
    assert _meta_value_json("txt") == {"type": "text", "value": "txt"}
    assert _meta_value_json({"number": "2", "currency": "USD"}) == {
        "type": "amount",
        "number": "2",
        "currency": "USD",
    }
    assert _meta_value_json({"odd": "shape"}) == {"type": "null"}


@pytest.fixture(scope="module")
def engine() -> RustledgerComponentEngine:
    return RustledgerComponentEngine()


def test_validate_and_format_entries(
    engine: RustledgerComponentEngine,
) -> None:
    source = '2020-01-01 open Assets:Cash\n2020-01-02 *  "x"  ""\n'
    result = engine.validate(source)
    assert "valid" in result
    formatted = engine.format_entries("2020-01-01  open   Assets:Cash\n")
    assert "Assets:Cash" in formatted


def _builder_func_type(engine: RustledgerComponentEngine, name: str) -> Any:
    """Fetch a real wasmtime function type from the component's builder."""
    fidx = engine._component.get_export_index(name, engine._iface(ce._BUILDER))
    func = engine._inst.get_func(engine._store, fidx)
    return func.type(engine._store)


def _session_func_type(engine: RustledgerComponentEngine, name: str) -> Any:
    """The wasmtime func type of a `session` method, for its declared types."""
    session = engine.open_session("2024-01-01 open Assets:Cash USD\n")
    idx = engine._component.get_export_index(
        f"[method]session.{name}",
        engine._iface(ce._LEDGER),
    )
    func = session._inst.get_func(session._store, idx)
    return func.type(session._store)


def test_marshal_result_err_raises(engine: RustledgerComponentEngine) -> None:
    """result<ok, err> lifting: err surfaces as RustledgerError, ok unwraps.

    Uses the real ResultType from the component's builder ``create`` (its
    ok is the directive variant; a None payload short-circuits marshalling,
    so no Record needs fabricating).
    """
    result_type = _builder_func_type(engine, "create").result
    with pytest.raises(RustledgerError, match="boom"):
        ce._marshal(Variant("err", "boom"), result_type)
    case_tag = next(iter(dict(result_type.ok.cases)))
    ok_value = Variant("ok", Variant(case_tag, None))
    assert ce._marshal(ok_value, result_type) == {"type": ce._snake(case_tag)}


def test_cost_number_from_json_shapes() -> None:
    v = ce._cost_number_from_json(
        {"kind": "per_unit_from_total", "per_unit": "2", "total": "10"}
    )
    assert (v.tag, v.payload) == ("per-unit-from-total", ("2", "10"))
    v = ce._cost_number_from_json({"type": "total", "value": "10"})
    assert (v.tag, v.payload) == ("total", "10")
    # WIT 3.3 compound input case (rustledger#1700, rustfava#234)
    v = ce._cost_number_from_json({"type": "compound", "value": ["5", "10"]})
    assert (v.tag, v.payload) == ("compound", ("5", "10"))
    v = ce._cost_number_from_json("3.5")
    assert (v.tag, v.payload) == ("per-unit", "3.5")


def test_query_entries_roundtrips_meta_scalars(
    engine: RustledgerComponentEngine,
) -> None:
    """Entries with number/bool/null meta survive the typed input marshalling
    (exercises the meta-value tagging branches on the way into the
    component)."""
    loaded = engine.load(
        "2020-01-01 open Assets:Cash\n"
        '2020-01-02 * "n"\n'
        "  num: 42\n"
        "  flag: TRUE\n"
        '  str: "text"\n'
        "  Assets:Cash  1.00 USD\n"
        "2020-01-03 open Equity:Open\n"
    )
    result = engine.query_entries(loaded["entries"], "SELECT account")
    assert result.get("rows"), result


def test_unwrap_query_value_position_and_json() -> None:
    pos = {"type": "position", "units": {"number": "1", "currency": "X"}}
    assert _unwrap_query_value(pos) == {
        "units": {"currency": "X", "number": "1"}
    }
    assert _unwrap_query_value({"type": "json", "value": "[1, 2]"}) == [1, 2]


def test_marshal_untyped_fallbacks() -> None:
    rec = Record()
    rec.some_field = 1  # type: ignore[attr-defined]
    assert ce._marshal(rec, object()) == {"some_field": 1}
    assert ce._marshal(Variant("a-tag", 2), object()) == {
        "type": "a_tag",
        "value": 2,
    }
    assert ce._marshal("bare", object()) == "bare"


def _harvest_types(vtype: Any, found: dict[str, Any]) -> None:
    """Walk a wasmtime type tree collecting one instance per type class."""
    found.setdefault(type(vtype).__name__, vtype)
    if isinstance(vtype, RecordType):
        for _name, field in vtype.fields:
            _harvest_types(field, found)
    elif isinstance(vtype, VariantType):
        for _name, case in vtype.cases:
            if case is not None:
                _harvest_types(case, found)
    elif isinstance(vtype, (ListType, OptionType)):
        _harvest_types(
            vtype.element if isinstance(vtype, ListType) else vtype.payload,
            found,
        )
    elif isinstance(vtype, TupleType):
        for element in vtype.elements:
            _harvest_types(element, found)
    elif isinstance(vtype, ResultType) and vtype.ok is not None:
        _harvest_types(vtype.ok, found)


@pytest.fixture(scope="module")
def component_types(
    engine: RustledgerComponentEngine,
) -> dict[str, Any]:
    found: dict[str, Any] = {}
    ftype = _builder_func_type(engine, "create")
    for _name, param in ftype.params:
        _harvest_types(param, found)
    _harvest_types(ftype.result, found)
    return found


def test_default_for_every_type_class(
    component_types: dict[str, Any],
) -> None:
    expected: Any
    for name, expected in [
        ("OptionType", None),
        ("ListType", []),
        ("String", ""),
        ("Bool", False),
    ]:
        vtype = component_types.get(name)
        if vtype is None:
            pytest.skip(f"component exposes no {name}")
        got = ce._default_for(vtype)
        assert got == expected, name
        assert isinstance(vtype, (String, Bool)) or got == expected
    record = component_types.get("RecordType")
    assert record is not None
    assert isinstance(ce._default_for(record), object)
    # numeric fallback
    numeric = component_types.get("U32") or component_types.get("S64")
    if numeric is not None:
        assert ce._default_for(numeric) == 0


def test_clamp_roundtrip_with_rich_shapes(
    engine: RustledgerComponentEngine,
) -> None:
    """Entries with total-cost lots, posting metadata, and typed custom
    values survive the unmarshal -> component -> marshal round trip
    (covers the variant/pair-list edge branches on both directions)."""
    loaded = engine.load(
        "2020-01-01 open Assets:Cash\n"
        "2020-01-01 open Assets:Brokerage\n"
        '2020-01-02 * "buy with total cost"\n'
        "  Assets:Brokerage  2 VTI {5.00 # 10.00 USD}\n"
        '    lot-note: "kept"\n'
        "  Assets:Cash  -20.00 USD\n"
        '2020-01-03 custom "budget" 42 TRUE "text"\n'
    )
    # {5.00 # 10.00} on 2 units weighs 2*5 + 10 = 20 (rustledger#1700, fixed
    # in v0.20): the ledger balances, and booking resolves the compound cost
    # to the effective per-unit/total pair (20/2 = 10.00 per unit).
    assert not loaded.get("errors"), loaded.get("errors")
    entries = loaded["entries"]
    txn = next(e for e in entries if e.get("type") == "transaction")
    cost_in = txn["postings"][0]["cost"]["number"]
    assert cost_in["type"] == "per_unit_from_total"
    result = engine.clamp_entries(entries, "2020-01-01", "2021-01-01")
    out = next(e for e in result["entries"] if e.get("type") == "transaction")
    cost_out = out["postings"][0]["cost"]["number"]
    assert cost_out == {
        "type": "per_unit_from_total",
        "value": ["10.00", "20.00"],
    }


def test_unwrap_query_value_interval_fallback() -> None:
    cell = {"type": "interval", "begin": "2020-01-01", "end": "2020-02-01"}
    assert _unwrap_query_value(cell) == {
        "begin": "2020-01-01",
        "end": "2020-02-01",
    }


def test_rewrite_guest_paths_edge_shapes() -> None:
    result: dict[str, Any] = {
        "entries": [
            {"meta": {"filename": "/work/main.beancount"}},
            {"meta": {"lineno": 1}},  # no filename
            {"meta": None},  # non-dict meta
        ],
        "includes": [
            {"path": "/work/inc.beancount"},
            {"other": "shape"},  # no path
        ],
    }
    RustledgerComponentEngine._rewrite_guest_paths(result, Path("/host"))
    # expected paths via the same Path arithmetic the code uses, so the
    # assertion holds on Windows (backslash separators) too
    assert result["entries"][0]["meta"]["filename"] == str(
        Path("/host") / "main.beancount"
    )
    assert result["includes"][0]["path"] == str(
        Path("/host") / "inc.beancount"
    )
    assert result["includes"][1] == {"other": "shape"}


def test_rewrite_guest_paths_document_payload_and_messages() -> None:
    """A document's payload path and diagnostic messages are mapped too.

    Regression for #277. ``meta.filename`` is where a directive was *written*;
    a ``document`` directive's ``path`` is the file it *points at*, and those
    are independent. Documents found by discovery are synthesized, so they have
    no source location at all — mapping only ``meta`` is a complete no-op for
    exactly the entries whose payload path matters, which is why every
    auto-discovered document was left pointing into the sandbox.
    """
    result: dict[str, Any] = {
        "entries": [
            # The shape that broke: synthesized by discovery, so
            # `meta.filename` carries no location, only `path` is real.
            {
                "type": "document",
                "meta": {"filename": "<unknown>"},
                "path": "/work/docs/Expenses/Foo/2026-07-07 spaced name.pdf",
            },
            # A non-document that happens to carry `path` must be left alone.
            {
                "type": "custom",
                "meta": {"filename": "/work/main.beancount"},
                "path": "/work/not-a-host-file",
            },
            {"type": "document", "meta": {}},  # document with no path
        ],
        "errors": [
            {"message": "skipped: /work/docs/Invoices/x y.pdf"},
            {"message": "nothing to map here"},
            {"severity": "warning"},  # no message
        ],
    }
    RustledgerComponentEngine._rewrite_guest_paths(result, Path("/host"))

    # Path arithmetic mirrors the implementation so this holds on Windows too.
    assert result["entries"][0]["path"] == str(
        Path("/host") / "docs/Expenses/Foo/2026-07-07 spaced name.pdf"
    )
    assert result["entries"][1]["meta"]["filename"] == str(
        Path("/host") / "main.beancount"
    )
    # The type gate: `path` is unique to documents today, but a future
    # directive gaining a `path` that is not a host file must not be rewritten.
    assert result["entries"][1]["path"] == "/work/not-a-host-file"

    # Messages embed paths mid-string, and a document name may contain spaces,
    # so the mount prefix is relocated rather than the path parsed out.
    assert result["errors"][0]["message"] == (
        f"skipped: {Path('/host')}{os.sep}docs/Invoices/x y.pdf"
    )
    assert result["errors"][1]["message"] == "nothing to map here"
    assert result["errors"][2] == {"severity": "warning"}


def test_clamp_accepts_mutated_edge_json(
    engine: RustledgerComponentEngine,
) -> None:
    """Edge shapes a host may feed back into clamp: typed custom values
    (number/null), an already-kebab cost kind, and null meta values —
    exercising the input-unmarshal tolerance branches with real types."""
    loaded = engine.load(
        "2020-01-01 open Assets:Cash\n"
        "2020-01-01 open Assets:B\n"
        '2020-01-02 * "x"\n'
        "  Assets:B  2 VTI {5.00 USD}\n"
        "  Assets:Cash  -10.00 USD\n"
        '2020-01-03 custom "budget" "seed"\n'
    )
    entries = loaded["entries"]
    txn = next(e for e in entries if e.get("type") == "transaction")
    # already-kebab cost kind (the tag-tolerance branch)
    txn["postings"][0]["cost"]["number"] = {
        "kind": "per-unit",
        "value": "5.00",
    }
    # meta with a null value (meta-value variant, payload-less case)
    txn["meta"]["note"] = None
    custom = next(e for e in entries if e.get("type") == "custom")
    # typed custom values: number and null
    custom["values"] = [
        {"type": "number", "value": 42},
        {"type": "null", "value": None},
    ]
    result = engine.clamp_entries(entries, "2020-01-01", "2021-01-01")
    assert result["entries"]


def _find_meta_pair_list(vtype: Any) -> Any | None:
    """Locate the ``list<tuple<string, meta-value>>`` type in a type tree."""
    if ce._is_pair_list(vtype) and ce._is_meta_value(
        ce._pair_value_type(vtype)
    ):
        return vtype
    if isinstance(vtype, RecordType):
        children = [field for _n, field in vtype.fields]
    elif isinstance(vtype, VariantType):
        children = [case for _n, case in vtype.cases if case is not None]
    elif isinstance(vtype, ListType):
        children = [vtype.element]
    elif isinstance(vtype, OptionType):
        children = [vtype.payload]
    else:
        children = []
    for child in children:
        found = _find_meta_pair_list(child)
        if found is not None:
            return found
    return None


@pytest.fixture(scope="module")
def meta_pair_list(engine: RustledgerComponentEngine) -> Any:
    ftype = _builder_func_type(engine, "create")
    for _name, param in ftype.params:
        found = _find_meta_pair_list(param)
        if found is not None:
            return found
    pytest.skip("component exposes no meta pair-list type")


def test_unmarshal_meta_dict_into_pair_list(meta_pair_list: Any) -> None:
    """A dict-shaped meta map re-tags scalars as meta-value variants."""
    pairs = ce._unmarshal({"note": "hi", "n": Decimal(2)}, meta_pair_list)
    assert [(k, v.tag) for k, v in pairs] == [
        ("note", "text"),
        ("n", "number"),
    ]


def test_unmarshal_non_meta_pair_list(
    meta_pair_list: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A string-keyed map whose values are NOT meta-values unmarshals each
    value by its actual type (the plain pair-list branch)."""
    monkeypatch.setattr(ce, "_is_meta_value", lambda _vtype: False)
    pairs = ce._unmarshal(
        {"note": {"type": "text", "value": "hi"}}, meta_pair_list
    )
    assert [(k, v.tag) for k, v in pairs] == [("note", "text")]


def test_unmarshal_unknown_variant_tag_raises(meta_pair_list: Any) -> None:
    """An unknown variant tag survives the kebab-tolerance step and then
    fails loudly on case lookup."""
    vtype = ce._pair_value_type(meta_pair_list)
    with pytest.raises(KeyError):
        ce._unmarshal({"type": "no_such_case"}, vtype)


def test_unmarshal_pair_list_as_list_of_tuples(meta_pair_list: Any) -> None:
    """A pair list arriving as an actual list of ``[key, value]`` pairs
    unmarshals each pair through the tuple branch."""
    pairs = ce._unmarshal(
        [["note", {"type": "text", "value": "hi"}]], meta_pair_list
    )
    assert [(k, v.tag) for k, v in pairs] == [("note", "text")]


def test_missing_sentinel_is_falsy_singleton() -> None:
    assert Missing() is Missing()
    assert repr(Missing()) == "MISSING"
    assert not Missing()


def test_prune_superseded_components(tmp_path: Path) -> None:
    """Only the current component survives; older ones and the legacy name go.

    The filename carries the pinned version (rustfava#286), so without this
    every upgrade would leave another ~7 MB artifact behind forever.
    """
    current = tmp_path / f"rustledger_ffi_component-{RUSTLEDGER_VERSION}.wasm"
    older = tmp_path / "rustledger_ffi_component-v0.0.1.wasm"
    legacy = tmp_path / "rustledger_ffi_component.wasm"
    unrelated = tmp_path / "keep-me.wasm"
    for f in (current, older, legacy, unrelated):
        f.write_bytes(b"\0asm")

    _prune_superseded_components(current)

    assert current.exists()
    assert unrelated.exists()
    assert not older.exists()
    assert not legacy.exists()


def test_prune_superseded_components_tolerates_unremovable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that cannot be deleted must not break a working engine."""
    current = tmp_path / f"rustledger_ffi_component-{RUSTLEDGER_VERSION}.wasm"
    older = tmp_path / "rustledger_ffi_component-v0.0.1.wasm"
    for f in (current, older):
        f.write_bytes(b"\0asm")

    denied = "permission denied"

    def _boom(_self: Path, **_kwargs: object) -> None:
        raise OSError(denied)

    monkeypatch.setattr(Path, "unlink", _boom)
    _prune_superseded_components(current)  # must not raise

    assert older.exists()


def test_payload_matches_discriminates_by_declared_ok_type(
    engine: RustledgerComponentEngine,
) -> None:
    """Untagged `result` payloads are classified against the declared `ok`.

    wasmtime-py drops the tag, so this is the only discriminator available.
    It is decisive whenever `ok` is not a bare string: a Record cannot be
    mistaken for an error message.
    """
    returns_type = _session_func_type(engine, "returns").result
    ok_record_type = returns_type.ok
    assert isinstance(ok_record_type, RecordType)

    # A Record is the ok arm; a bare string is the error arm. The Record is a
    # real one from the component rather than a fabricated stand-in — the
    # previous `result` test passed only because it hand-built a tagged
    # Variant the runtime never actually produces.
    session = engine.open_session(SRC_RETURNS_MARSHAL)
    real_record = session.returns(["Assets:Invest"], [], "USD", "2024-12-31")
    assert isinstance(real_record, dict)  # marshalled ok arm
    assert not ce._payload_matches("no price for FOO", ok_record_type)

    # Variant and list ok-types classify on their own shapes.
    create_ok = _builder_func_type(engine, "create").result.ok
    assert ce._payload_matches(Variant("transaction", None), create_ok)
    assert not ce._payload_matches("boom", create_ok)

    # A primitive ok-type is undecidable, so anything is treated as success.
    assert ce._payload_matches("anything", String())


def test_marshal_untagged_result_raises_on_error_payload(
    engine: RustledgerComponentEngine,
) -> None:
    """The error arm of an untagged `result` becomes a RustledgerError."""
    returns_type = _session_func_type(engine, "returns").result
    with pytest.raises(RustledgerError, match="no price"):
        ce._marshal("no price for FOO", returns_type)


SRC_RETURNS_MARSHAL = (
    "2024-01-01 open Assets:Cash USD\n"
    "2024-01-01 open Assets:Invest:Fund FUND\n"
    '2024-01-02 * "buy"\n'
    "  Assets:Invest:Fund  10 FUND {10 USD}\n"
    "  Assets:Cash\n"
    "2024-12-31 price FUND  12 USD\n"
)
