This is an example of how `uv` can be used to set up rustfava in a project
folder, easily allowing adding more dependencies and writing personal importers.

The package in `src/personal_ledger` is installed into the project's virtual
environment, so modules in it can be used directly from your import config. The
CSV importer in `importers.py` is set up in `import_config.py`, which the ledger
points to with the `import-config` option, together with an import hook that
adds the balancing posting for known payees.

To try it out, run `uv run rustfava ledger.beancount` in this folder, which
starts rustfava on the included example ledger. The import page then offers to
import the example CSV file in `downloads`.

Upstream Fava's version of this example also ships a Beancount plugin written
in Python. rustfava does not run Python plugins that a ledger declares, so that
part is left out here.
