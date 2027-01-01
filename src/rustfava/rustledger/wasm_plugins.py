"""Run a ledger's WebAssembly plugins (``plugin "x.wasm"``) on the host.

rustfava's engine is rustledger compiled to a WebAssembly component, and a
component cannot host nested guests. So the engine cannot run a ledger's
``.wasm`` plugins itself: it reports that the plugin "requires the
wasm-plugins feature" and carries on. The native ``rledger`` runs such plugins
in a wasmtime sandbox; this module does the same with the ``wasmtime`` package
rustfava already ships, speaking the plugin ABI of ``rustledger-plugin-types``:

- The plugin exports ``memory``, ``alloc(size) -> ptr``, ``process(ptr, len)
  -> u64`` and ``__rustledger_abi_version() -> u32``, and imports nothing.
- ``process`` is handed a MessagePack ``PluginInput`` (the directives, a few
  options and the plugin's config string) and returns ``ptr << 32 | len`` of a
  MessagePack ``PluginOutput`` (one op per directive, plus errors).

Two things differ from a native run, and both follow from the engine having
finished before the plugin starts:

- The plugin sees the entries as loaded: after every built-in plugin the
  ledger names, wherever in that list the ``.wasm`` plugin is written, and
  with the transactions that stand in for ``pad`` directives.
- Only what the plugin *reports* is used. A plugin that changes, adds or
  removes directives has those changes ignored, with an error saying so, since
  the entries could not be booked and validated again.

The entries are rebuilt from what the engine exports, which knows less than
the engine does. Compared with a native run (checked with a plugin that echoes
its input, on a ledger with every directive type):

- metadata that is a date, a number, an account, a currency, a tag or a link
  reaches the plugin as a string;
- a total price (``@@``) reaches it as the per-unit price it was booked to;
- postings carry no source span, and one whose amount was filled in is not
  marked ``__automatic__``.
"""

from __future__ import annotations

from threading import Lock
from typing import Any
from typing import TYPE_CHECKING

import msgspec
from wasmtime import Config
from wasmtime import Engine
from wasmtime import Func
from wasmtime import Instance
from wasmtime import Memory
from wasmtime import Module
from wasmtime import Store
from wasmtime import Trap
from wasmtime import WasmtimeError

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Mapping
    from collections.abc import Sequence
    from pathlib import Path

    from rustfava.helpers import BeancountError

#: The ABI versions of ``rustledger-plugin-types`` (``ABI_VERSION`` in that
#: crate) whose directive plugins this host can run: 3 is rustledger 0.25's,
#: and 4 changed only what importers exchange. A plugin built for any other
#: version is refused rather than fed data it would misread, so a new version
#: goes in here once its ``PluginInput`` and ``PluginOutput`` are known to be
#: the ones written below.
PLUGIN_ABI_VERSIONS = frozenset({3, 4})

_ABI_VERSION_EXPORT = "__rustledger_abi_version"

# The native sandbox's defaults: 256 MiB of memory and 30 seconds, counted as
# fuel at a nominal billion instructions per second.
_MAX_MEMORY = 256 * 1024 * 1024
_MAX_FUEL = 30 * 1_000_000_000

# Entry metadata that is the engine's own rather than the user's.
_ENGINE_META_KEYS = frozenset({"filename", "lineno", "hash"})

# The `value-type` of a `custom` argument, by the tag the plugin knows it by.
_CUSTOM_VALUE_TAGS = {
    "account": "account",
    "currency": "currency",
    "date": "date",
    "int": "number",
    "link": "link",
    "number": "number",
    "string": "string",
    "tag": "tag",
}

_U32 = 0xFFFF_FFFF


class WasmPluginError(Exception):
    """A WebAssembly plugin could not be run."""


def is_wasm_plugin(name: str) -> bool:
    """Whether a ``plugin`` directive names a WebAssembly plugin."""
    return name.lower().endswith(".wasm")


# --------------------------------------------------------------------------
# PluginInput: the engine's exported entries, in the plugin's wire form.
#
# rustledger encodes with rmp-serde's default configuration, which writes a
# struct as an array of its fields in declaration order. `DirectiveWrapper` is
# the exception: it flattens its payload, so it is a map. The lists below are
# therefore in the order of the struct definitions in rustledger-plugin-types.


def _amount(amount: Mapping[str, Any] | None) -> list[str] | None:
    """`AmountData`: [number, currency]."""
    if amount is None:
        return None
    return [str(amount["number"]), str(amount["currency"])]


def _cost_number(number: Mapping[str, Any] | None) -> list[str] | None:
    """`CostNumberData`, tagged by `kind`: [kind, ...fields]."""
    if number is None:
        return None
    kind = str(number["type"])
    value = number["value"]
    if kind in {"per_unit", "total"}:
        return [kind, str(value)]
    # `compound` and `per_unit_from_total` carry (per_unit, total).
    return [kind, str(value[0]), str(value[1])]


def _cost(cost: Mapping[str, Any] | None) -> list[Any] | None:
    """`CostData`: [number, currency, date, label, merge]."""
    if cost is None:
        return None
    return [
        _cost_number(cost.get("number")),
        cost.get("currency"),
        cost.get("date"),
        cost.get("label"),
        False,
    ]


def _price(price: Mapping[str, Any] | None) -> list[Any] | None:
    """`PriceAnnotationData`: [is_total, amount, number, currency]."""
    if price is None:
        return None
    return [False, _amount(price), None, None]


def _meta_value(value: object) -> list[Any]:
    """`MetaValueData`, tagged by `type` next to `value`: [type, value]."""
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, dict) and {"number", "currency"} <= value.keys():
        return ["amount", _amount(value)]
    return ["string", "" if value is None else str(value)]


def _metadata(meta: Mapping[str, Any] | None) -> list[list[Any]]:
    """User metadata as (key, value) pairs, sorted by key like rustledger."""
    return [
        [key, _meta_value(value)]
        for key, value in sorted((meta or {}).items())
        if key not in _ENGINE_META_KEYS
    ]


def _custom_value(value: Mapping[str, Any]) -> list[Any]:
    """A `custom` argument, which keeps its type, as a `MetaValueData`."""
    kind = str(value.get("type", "string"))
    payload = value.get("value")
    if kind == "bool":
        return ["bool", bool(payload)]
    if kind == "amount" and isinstance(payload, dict):
        return ["amount", _amount(payload)]
    tag = _CUSTOM_VALUE_TAGS.get(kind, "string")
    return [tag, "" if payload is None else str(payload)]


def _posting(posting: Mapping[str, Any]) -> list[Any]:
    """`PostingData`: [account, units, cost, price, flag, metadata, span]."""
    return [
        posting["account"],
        _amount(posting.get("units")),
        _cost(posting.get("cost")),
        _price(posting.get("price")),
        posting.get("flag"),
        _metadata(posting.get("meta")),
        None,
    ]


def _directive_fields(entry: Mapping[str, Any]) -> dict[str, Any]:  # noqa: PLR0911
    """The fields of a directive's `...Data` struct, by directive type."""
    kind = entry["type"]
    meta = _metadata(entry.get("meta"))
    if kind == "transaction":
        return {
            "flag": entry["flag"],
            "payee": entry.get("payee"),
            "narration": entry.get("narration") or "",
            "tags": list(entry.get("tags") or ()),
            "links": list(entry.get("links") or ()),
            "metadata": meta,
            "postings": [_posting(p) for p in entry.get("postings") or ()],
        }
    if kind == "balance":
        return {
            "account": entry["account"],
            "amount": _amount(entry["amount"]),
            "tolerance": entry.get("tolerance"),
            "metadata": meta,
        }
    if kind == "open":
        return {
            "account": entry["account"],
            "currencies": list(entry.get("currencies") or ()),
            "booking": entry.get("booking"),
            "metadata": meta,
        }
    if kind == "pad":
        return {
            "account": entry["account"],
            "source_account": entry["source_account"],
            "metadata": meta,
        }
    if kind == "event":
        return {
            "event_type": entry["event_type"],
            "value": entry["value"],
            "metadata": meta,
        }
    if kind in {"note", "document"}:
        return {
            "account": entry["account"],
            **(
                {"comment": entry["comment"]}
                if kind == "note"
                else {"path": entry["path"]}
            ),
            "tags": list(entry.get("tags") or ()),
            "links": list(entry.get("links") or ()),
            "metadata": meta,
        }
    if kind == "price":
        return {
            "currency": entry["currency"],
            "amount": _amount(entry["amount"]),
            "metadata": meta,
        }
    if kind == "query":
        return {
            "name": entry["name"],
            "query": entry["query_string"],
            "metadata": meta,
        }
    if kind == "custom":
        return {
            "custom_type": entry["custom_type"],
            "values": [_custom_value(v) for v in entry.get("values") or ()],
            "metadata": meta,
        }
    # close and commodity: one name each.
    key = "account" if kind == "close" else "currency"
    return {key: entry[key], "metadata": meta}


def directive_to_wire(entry: Mapping[str, Any]) -> dict[str, Any]:
    """An exported entry as a `DirectiveWrapper`."""
    wrapper: dict[str, Any] = {"date": entry["date"]}
    meta = entry.get("meta") or {}
    filename = meta.get("filename")
    # Entries that the engine made up have a placeholder name and no line.
    if filename and not str(filename).startswith("<") and meta.get("lineno"):
        wrapper["filename"] = str(filename)
        wrapper["lineno"] = int(meta["lineno"])
    wrapper["type"] = entry["type"]
    wrapper.update(_directive_fields(entry))
    return wrapper


def _options_to_wire(options: Mapping[str, Any]) -> list[Any]:
    """`PluginOptions`, with `PluginAccountTypes` inside it."""
    return [
        list(options.get("operating_currency") or ()),
        options.get("title"),
        [
            options.get("name_assets", "Assets"),
            options.get("name_liabilities", "Liabilities"),
            options.get("name_equity", "Equity"),
            options.get("name_income", "Income"),
            options.get("name_expenses", "Expenses"),
        ],
        [
            [currency, str(tolerance)]
            for currency, tolerance in (
                options.get("inferred_tolerance_default") or {}
            ).items()
        ],
        str(options.get("inferred_tolerance_multiplier", "0.5")),
        bool(options.get("infer_tolerance_from_cost", False)),
    ]


def encode_input(
    entries: Sequence[Mapping[str, Any]],
    options: Mapping[str, Any],
    config: str | None,
) -> bytes:
    """Encode a `PluginInput`: [directives, options, config]."""
    return msgspec.msgpack.encode(
        [
            [directive_to_wire(entry) for entry in entries],
            _options_to_wire(options),
            config,
        ]
    )


# --------------------------------------------------------------------------
# Running a plugin.

_engine: Engine | None = None
_modules: dict[Path, tuple[tuple[int, int], Module]] = {}
_lock = Lock()


def _load_module(path: Path) -> tuple[Engine, Module]:
    """Compile a plugin, once for as long as its file does not change."""
    global _engine  # noqa: PLW0603
    stat = path.stat()
    stamp = (stat.st_mtime_ns, stat.st_size)
    with _lock:
        if _engine is None:
            config = Config()
            config.consume_fuel = True
            _engine = Engine(config)
        cached = _modules.get(path)
        if cached is not None and cached[0] == stamp:
            return _engine, cached[1]
        module = Module(_engine, path.read_bytes())
        if module.imports:
            wanted = ", ".join(
                f"{imp.module}.{imp.name}" for imp in module.imports
            )
            msg = f"it imports from the host ({wanted}), which is not allowed"
            raise WasmPluginError(msg)
        _modules[path] = (stamp, module)
        return _engine, module


def _run(path: Path, payload: bytes) -> bytes:
    """Run a plugin's `process` on an encoded input, in a sandbox."""
    engine, module = _load_module(path)
    store = Store(engine)
    store.set_fuel(_MAX_FUEL)
    store.set_limits(memory_size=_MAX_MEMORY)
    exports = Instance(store, module, []).exports(store)

    memory = exports.get("memory")
    alloc = exports.get("alloc")
    process = exports.get("process")
    if (
        not isinstance(memory, Memory)
        or not isinstance(alloc, Func)
        or not isinstance(process, Func)
    ):
        msg = "it does not export `memory`, `alloc` and `process`"
        raise WasmPluginError(msg)
    abi_version = exports.get(_ABI_VERSION_EXPORT)
    found = abi_version(store) if isinstance(abi_version, Func) else None
    if found not in PLUGIN_ABI_VERSIONS:
        declares = "no ABI version" if found is None else f"ABI v{found}"
        known = " or ".join(f"v{v}" for v in sorted(PLUGIN_ABI_VERSIONS))
        msg = (
            f"it declares {declares}, rustfava needs {known}: rebuild it "
            "against the rustledger-plugin-types of rustfava's rustledger "
            "version"
        )
        raise WasmPluginError(msg)

    pointer = alloc(store, len(payload)) & _U32
    memory.write(store, payload, pointer)
    packed = process(store, pointer, len(payload))
    start, length = (packed >> 32) & _U32, packed & _U32
    return bytes(memory.read(store, start, start + length))


def _decode_output(
    output: bytes, count: int
) -> tuple[list[tuple[str, str | None, int | None]], bool]:
    """Decode a `PluginOutput` into its errors and whether it changes entries.

    The output is ``[ops, errors]``. An op is an enum variant, written as a
    one-key map: ``{"Keep": index}`` leaves a directive as it is; ``Modify``,
    ``Insert`` and ``Delete`` do not. An error is ``[message, source_file,
    line_number, severity]``.
    """
    ops, errors = msgspec.msgpack.decode(output)
    kept = [op["Keep"] for op in ops if isinstance(op, dict) and "Keep" in op]
    changes = len(kept) != len(ops) or sorted(kept) != list(range(count))
    return [(str(e[0]), e[1], e[2]) for e in errors], changes


def run_wasm_plugins(
    plugins: Sequence[Mapping[str, Any]],
    entries: Sequence[Mapping[str, Any]],
    options: Mapping[str, Any],
    main_path: Path,
) -> list[BeancountError]:
    """Run the ``.wasm`` plugins among a ledger's plugins.

    Args:
        plugins: The ledger's plugins, as the engine lists them.
        entries: The loaded entries, as the engine exports them.
        options: The ledger's options, as the engine exports them.
        main_path: The ledger's main file. A plugin's path is relative to its
            folder and may not leave it.

    Returns:
        What the plugins report, and an error for each that could not be run.
    """
    from rustfava.helpers import BeancountError  # noqa: PLC0415

    base_dir = main_path.resolve().parent
    errors: list[BeancountError] = []

    def report(message: str, filename: str | None, lineno: int) -> None:
        source: dict[str, str | int] = {
            "filename": filename or str(main_path),
            "lineno": lineno,
        }
        errors.append(BeancountError(source, message, None))

    for plugin in plugins:
        name = str(plugin.get("name", ""))
        if not is_wasm_plugin(name):
            continue
        path = (base_dir / name).resolve()
        if not path.is_relative_to(base_dir):
            report(
                f"plugin path '{name}' is outside the ledger directory",
                None,
                0,
            )
            continue
        try:
            payload = encode_input(entries, options, plugin.get("config"))
            reported, changes = _decode_output(
                _run(path, payload), len(entries)
            )
        except (
            OSError,
            Trap,
            WasmtimeError,
            WasmPluginError,
            msgspec.MsgspecError,
            LookupError,
            TypeError,
            ValueError,
        ) as error:
            report(f"WASM plugin '{name}' could not be run: {error}", None, 0)
            continue
        for message, source_file, line in reported:
            if source_file is None or line is None:
                report(message, None, 0)
            else:
                report(message, source_file, line)
        if changes:
            report(
                f"WASM plugin '{name}' changes the ledger's directives. "
                "rustfava runs WASM plugins after the engine has finished, so "
                "only what they report is used and those changes are ignored.",
                None,
                0,
            )
    return errors
