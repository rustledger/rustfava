"""Loader functions for rustledger - replaces beancount.loader."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from os.path import normpath
from pathlib import Path
from typing import TYPE_CHECKING

from rustfava.beans.abc import Balance
from rustfava.beans.abc import Close
from rustfava.beans.abc import Document
from rustfava.beans.abc import Open
from rustfava.rustledger.backend import get_engine
from rustfava.rustledger.options import options_from_json
from rustfava.rustledger.types import cost_number_values
from rustfava.rustledger.types import directives_from_json
from rustfava.rustledger.wasm_plugins import is_wasm_plugin
from rustfava.rustledger.wasm_plugins import run_wasm_plugins

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

    from rustfava.beans.abc import Directive
    from rustfava.beans.types import BeancountOptions
    from rustfava.helpers import BeancountError

# How the engine's message for a ``.wasm`` plugin it cannot run begins (after
# the plugin's name); rustfava runs those plugins itself.
_NO_WASM_RUNTIME = "requires the wasm-plugins feature"

# The engine's codes for a balance assertion that failed, and for one that
# exceeded its explicit tolerance.
_FAILED_BALANCE_CODES = frozenset({"E2001", "E2002"})

# The engine's code for a `document` whose file it could not find.
_DOCUMENT_NOT_FOUND_CODE = "E8001"

# Same-date ordering used by beancount (``beancount.core.data.sorted``): open
# before balance before the rest, document/close last. The rustledger engine
# returns entries in source order, but fava's model (charts, balances, journal)
# assumes a date-sorted stream.
_ENTRY_SORT_ORDER = {Open: -2, Balance: -1, Document: 1, Close: 2}


def _sort_entries(entries: list[Directive]) -> list[Directive]:
    """Sort directives by (date, type, lineno), as beancount does."""

    def key(entry: Directive) -> tuple[object, int, int]:
        raw_lineno = (entry.meta or {}).get("lineno", 0)
        lineno = raw_lineno if isinstance(raw_lineno, int) else 0
        return (entry.date, _ENTRY_SORT_ORDER.get(type(entry), 0), lineno)

    return sorted(entries, key=key)


def _compute_display_precision(
    entries_json: list[dict[str, Any]],
) -> dict[str, int]:
    """Compute display precision from entries.

    This is a workaround until rustledger FFI returns display_precision
    from load-full command.
    """
    # Track precision counts per currency: {currency: {precision: count}}
    precision_counts: dict[str, Counter[int]] = {}

    def track_amount(amt: dict[str, Any] | None) -> None:
        if not amt:
            return
        number_str = amt.get("number", "")
        currency = amt.get("currency", "")
        if not number_str or not currency:
            return
        # Calculate precision from decimal places
        if "." in str(number_str):
            precision = len(str(number_str).split(".")[-1])
        else:
            precision = 0
        if currency not in precision_counts:
            precision_counts[currency] = Counter()
        precision_counts[currency][precision] += 1

    for entry in entries_json:
        entry_type = entry.get("type", "")

        if entry_type == "transaction":
            for posting in entry.get("postings", []):
                track_amount(posting.get("units"))
                if posting.get("cost"):
                    cost = posting["cost"]
                    per_unit, total = cost_number_values(cost.get("number"))
                    value = per_unit if per_unit is not None else total
                    if value is not None:
                        track_amount(
                            {
                                "number": str(value),
                                "currency": cost.get("currency"),
                            }
                        )
                track_amount(posting.get("price"))

        elif entry_type == "balance" or entry_type == "price":
            track_amount(entry.get("amount"))

    # Get most common precision for each currency
    result = {}
    for currency, counts in precision_counts.items():
        # counts is never empty: the Counter is created on first tracked amount
        result[currency] = counts.most_common(1)[0][0]

    return result


def _errors_from_json(
    errors_json: list[dict[str, Any]],
    filename: str = "<unknown>",
) -> list[BeancountError]:
    """Convert rustledger errors to Fava BeancountError format."""
    from rustfava.helpers import BeancountError

    result = []
    for err in errors_json:
        # The wasm component is built without the engine's ``python-plugins``
        # feature, so it reports declared Python plugins as an error. rustfava
        # runs those plugins itself (see ``_run_plugins``), so this particular
        # diagnostic is expected and must not surface to the user.
        message = str(err.get("message", ""))
        if "requires the python-plugins feature" in message:
            continue
        # Handle both old format (source dict) and new format (line field)
        if "source" in err:
            source = err["source"]
            err_filename = source.get("filename", filename)
            err_lineno = source.get("lineno") or 0
        else:
            # `filename` and `line` are options on the component:
            # present-but-None.
            err_filename = err.get("filename") or filename
            err_lineno = err.get("line") or 0

        result.append(
            BeancountError(
                source={
                    "filename": err_filename,
                    "lineno": err_lineno,
                },
                message=err.get("message", "Unknown error"),
                entry=None,
            )
        )
    return result


def _location(entry: dict[str, Any]) -> tuple[object, object]:
    """Where an exported entry is written: (file, line)."""
    meta = entry.get("meta") or {}
    return meta.get("filename"), meta.get("lineno")


def _attach_missing_balance_diffs(
    entries_json: list[dict[str, Any]],
    errors_json: list[dict[str, Any]],
) -> None:
    """Give failed balance assertions the difference the engine left out.

    The journal marks a `balance` as failed by its ``diff`` (computed minus
    asserted). The engine fills it in when it loads a string, but when it loads
    a file it only reports the failure as an error (rustledger as of v0.26).
    For those assertions the difference is worked out here from the entries:
    what the account and its sub-accounts held in that currency before the day
    of the assertion, with `pad` directives already expanded.
    """
    failed = {
        (error.get("filename"), error.get("line"))
        for error in errors_json
        if error.get("code") in _FAILED_BALANCE_CODES
    }
    if not failed:
        return
    for balance in entries_json:
        if (
            balance.get("type") != "balance"
            or balance.get("diff") is not None
            or _location(balance) not in failed
        ):
            continue
        account = balance["account"]
        currency = balance["amount"]["currency"]
        held = Decimal()
        for entry in entries_json:
            if (
                entry.get("type") != "transaction"
                or entry["date"] >= balance["date"]
            ):
                continue
            for posting in entry.get("postings") or ():
                units = posting.get("units")
                name = posting["account"]
                if (
                    units is not None
                    and units["currency"] == currency
                    and (name == account or name.startswith(account + ":"))
                ):
                    held += Decimal(units["number"])
        balance["diff"] = {
            "number": str(held - Decimal(balance["amount"]["number"])),
            "currency": currency,
        }


def _resolve_document_paths(entries_json: list[dict[str, Any]]) -> None:
    """Make the relative paths of `document` directives absolute.

    Such a path is relative to the file its directive is written in. Newer
    rustledger hands it over resolved (rustledger#3482); 0.25 hands it over as
    written, and rustfava would then look for the file relative to the folder
    it happened to be started in.
    """
    for entry in entries_json:
        if entry.get("type") != "document":
            continue
        path = Path(str(entry["path"]))
        source, _ = _location(entry)
        if (
            not path.is_absolute()
            and isinstance(source, str)
            and not source.startswith("<")
        ):
            entry["path"] = normpath(Path(source).parent / path)


def _without_found_documents(
    errors_json: list[dict[str, Any]],
    entries_json: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop "Document file not found" for documents that do exist.

    The engine looks from inside a sandbox that holds only the ledger's folder.
    A document outside it, reached through a symlink or named by an absolute
    path, cannot be seen from there and is reported as missing. rustfava is not
    confined like that, so it looks again before passing the error on.
    """
    if not any(
        error.get("code") == _DOCUMENT_NOT_FOUND_CODE for error in errors_json
    ):
        return errors_json
    documents = {
        _location(entry): entry
        for entry in entries_json
        if entry.get("type") == "document"
    }

    def exists(error: dict[str, Any]) -> bool:
        document = documents.get((error.get("filename"), error.get("line")))
        if document is None:
            return False
        path = Path(str(document["path"]))
        if not path.is_absolute():
            path = Path(str(error["filename"])).parent / path
        return path.exists()

    return [
        error
        for error in errors_json
        if error.get("code") != _DOCUMENT_NOT_FOUND_CODE or not exists(error)
    ]


def _run_plugins(
    entries: list[Directive],
    plugins: list[dict[str, Any]],
    options: BeancountOptions,
) -> tuple[list[Directive], list[BeancountError]]:
    """Run Python plugins on entries.

    Args:
        entries: List of parsed entries
        plugins: List of plugin specs from rustledger ({"name": "...", "config": "..."})
        options: Beancount options dict

    Returns:
        Tuple of (processed entries, plugin errors)
    """
    import importlib

    from rustfava.helpers import BeancountError

    all_errors: list[BeancountError] = []

    for plugin_spec in plugins:
        plugin_name = plugin_spec.get("name", "")
        plugin_config = plugin_spec.get("config")

        if not plugin_name:
            continue

        # Skip auto_accounts - handled natively by rustledger. The engine
        # reports it by its short name; older versions used the fully-qualified
        # `beancount.plugins.auto_accounts`, so accept both.
        if plugin_name in (
            "auto_accounts",
            "beancount.plugins.auto_accounts",
        ):
            continue

        try:
            module = importlib.import_module(plugin_name)
        except ImportError as e:
            all_errors.append(
                BeancountError(
                    source={"filename": "<plugin>", "lineno": 0},
                    message=f"Failed to import plugin '{plugin_name}': {e}",
                    entry=None,
                )
            )
            continue

        # Get plugin functions from __plugins__ attribute
        plugin_funcs = getattr(module, "__plugins__", [])
        if not plugin_funcs:
            # Try using the module name as the function name
            func_name = plugin_name.split(".")[-1]
            if hasattr(module, func_name):
                plugin_funcs = [func_name]

        for func_name in plugin_funcs:
            plugin_fn = getattr(module, func_name, None)
            if plugin_fn is None:
                continue

            try:
                # Call plugin: (entries, options) -> (entries, errors)
                if plugin_config is not None:
                    entries, plugin_errors = plugin_fn(entries, plugin_config)
                else:
                    entries, plugin_errors = plugin_fn(entries, options)

                # Convert any plugin errors to our error format
                for err in plugin_errors:
                    if isinstance(err, BeancountError):
                        all_errors.append(err)
                    else:
                        all_errors.append(
                            BeancountError(
                                source=getattr(
                                    err,
                                    "source",
                                    {"filename": "<plugin>", "lineno": 0},
                                ),
                                message=getattr(err, "message", str(err)),
                                entry=getattr(err, "entry", None),
                            )
                        )
            except Exception as e:
                all_errors.append(
                    BeancountError(
                        source={"filename": "<plugin>", "lineno": 0},
                        message=f"Plugin '{plugin_name}.{func_name}' raised: {e}",
                        entry=None,
                    )
                )

    return list(entries), all_errors


def load_string(
    value: str,
    filename: str = "<string>",
) -> tuple[
    Sequence[Directive],
    Sequence[BeancountError],
    BeancountOptions,
]:
    """Load a Beancount string.

    Args:
        value: Beancount source code
        filename: Filename to use in metadata

    Returns:
        Tuple of (entries, errors, options)
    """
    engine = get_engine()
    # expand_pads materializes `pad` directives into Padding transactions so
    # the journal/balance views match `rledger` (rustfava #192).
    result = engine.load(value, filename, expand_pads=True)

    entries = list(directives_from_json(result.get("entries", [])))
    errors = list(_errors_from_json(result.get("errors", []), filename))
    options = options_from_json(result.get("options", {}))

    # Run Python plugins if any are specified
    plugins = result.get("plugins", [])
    if plugins:
        entries, plugin_errors = _run_plugins(entries, plugins, options)
        errors.extend(plugin_errors)

    return _sort_entries(entries), errors, options


def load_uncached(
    beancount_file_path: str,
    *,
    is_encrypted: bool = False,
) -> tuple[
    Sequence[Directive],
    Sequence[BeancountError],
    BeancountOptions,
]:
    """Load a Beancount file.

    Uses rustledger's load-full command which handles:
    - Include resolution with cycle detection
    - Path security (prevents path traversal)
    - GPG decryption for encrypted files
    - Native plugin execution (auto_accounts)
    - Entry sorting

    Args:
        beancount_file_path: Path to the main beancount file
        is_encrypted: Ignored - rustledger handles GPG decryption

    Returns:
        Tuple of (entries, errors, options)
    """
    del is_encrypted  # Rustledger handles GPG decryption automatically

    main_path = Path(beancount_file_path)
    engine = get_engine()

    # auto_accounts is a synth plugin the engine runs from the ledger's own
    # ``plugin "..."`` declaration during loading; it must NOT be passed via the
    # ``plugins`` argument, which routes to the regular (post-booking) plugin
    # runner and reports a spurious "Unknown plugin: auto_accounts" error.
    # Entry sorting is handled below by ``_sort_entries``.
    # expand_pads materializes `pad` directives into Padding transactions so
    # the journal/balance views match `rledger` (rustfava #192).
    result = engine.load_full(str(main_path), expand_pads=True)

    entries_json = result.get("entries", [])
    _resolve_document_paths(entries_json)
    errors_json = _without_found_documents(
        result.get("errors", []), entries_json
    )
    _attach_missing_balance_diffs(entries_json, errors_json)

    # Compute display_precision if not provided by FFI (workaround)
    options_json = result.get("options", {})
    if not options_json.get("display_precision"):
        options_json["display_precision"] = _compute_display_precision(
            entries_json
        )

    entries = _sort_entries(list(directives_from_json(entries_json)))
    errors = list(_errors_from_json(errors_json, str(main_path)))
    options = options_from_json(options_json)

    # The engine is a WebAssembly component and cannot run the ledger's
    # ``.wasm`` plugins inside itself: it says so and carries on. Run them
    # here, and put what they report in place of that refusal.
    plugins = result.get("plugins", [])
    if any(is_wasm_plugin(str(plugin.get("name", ""))) for plugin in plugins):
        errors = [
            error
            for error in errors
            if _NO_WASM_RUNTIME not in str(error.message)
        ]
        errors.extend(
            run_wasm_plugins(plugins, entries_json, options_json, main_path)
        )

    # Set include list and filename in options
    # The engine lists the main file too, by its resolved path; keep the name
    # it was opened by, which a symlink makes a different one.
    resolved_main = str(main_path.resolve())
    options["include"] = [
        str(main_path),
        *(
            include["path"]
            for include in result.get("includes", [])
            if include["path"] != resolved_main
        ),
    ]
    options["filename"] = str(main_path)

    return entries, errors, options
