# Syncing with Upstream Fava

rustfava is a fork of [Fava](https://github.com/beancount/fava) that replaces
the beancount parser with
[rustledger](https://github.com/rustledger/rustledger). This document describes
how to sync relevant changes from upstream.

## Background

The fork diverges significantly from upstream in the backend:

| Component       | Fava                        | rustfava               |
| --------------- | --------------------------- | ---------------------- |
| Parser          | Python beancount            | rustledger (WASM)      |
| Core modules    | `fava/core/`, `fava/beans/` | `rustfava/rustledger/` |
| Package manager | npm                         | bun                    |

The frontend is largely unchanged and can usually accept upstream patches.

## Checking for Upstream Changes

```bash
# Fetch upstream
git fetch upstream

# Find the common ancestor (fork point)
git merge-base main upstream/main

# Count commits since fork
git rev-list --count $(git merge-base main upstream/main)..upstream/main

# List upstream commits since fork
git log --oneline $(git merge-base main upstream/main)..upstream/main
```

## Categorizing Commits

Review each upstream commit and categorize:

### Safe to cherry-pick

- **Frontend changes** (`frontend/src/`) - UI, routing, components
- **Documentation** (`docs/`, `*.md`)
- **Templates** (`src/fava/templates/`)
- **Static assets** (`src/fava/static/`)
- **Extension API** (if not touching core)

### Requires review

- **Tests** - may reference beancount-specific behavior
- **API endpoints** - check if they depend on beancount types

### Cannot cherry-pick

- **Core modules** - `src/fava/core/`, `src/fava/beans/`
- **Beancount imports** - anything importing from `beancount.*`
- **Inventory/position logic** - replaced by rustledger

## Cherry-Pick Workflow

```bash
# 1. Create a sync branch
git checkout main
git pull origin main
git checkout -b sync/upstream-YYYY-MM

# 2. Cherry-pick safe commits (oldest first)
git cherry-pick <commit-hash>

# 3. If conflicts occur, resolve them:
#    - For package-lock.json conflicts: git rm frontend/package-lock.json
#    - For renamed files (fava -> rustfava): update paths
#    - For deleted files: skip the commit with git cherry-pick --skip

# 4. Update lockfile if package.json changed
nix develop --command bash -c "cd frontend && bun install"
git add frontend/bun.lock
git commit -m "chore: update bun.lock for upstream sync"

# 5. Test the build
nix develop --command bash -c "cd frontend && bun run build"
nix develop --command bash -c "just test"

# 6. Push and create PR
git push -u origin sync/upstream-YYYY-MM
gh pr create --title "chore: sync upstream fava changes (Month YYYY)"
```

## Common Conflicts

### package-lock.json

rustfava uses bun instead of npm. Remove the conflicting file:

```bash
git rm frontend/package-lock.json
git cherry-pick --continue
```

### File renames (fava -> rustfava)

Upstream references `src/fava/` but rustfava uses `src/rustfava/`. The
cherry-pick usually handles this via directory mapping, but manual fixes may be
needed.

### Deleted core files

If upstream modifies files that rustfava deleted (like `core/inventory.py`),
skip the commit:

```bash
git cherry-pick --skip
```

## After Syncing

1. **Run the test suite**: `just test`
1. **Build the frontend**: `just frontend`
1. **Manual testing**: Start the app and verify functionality
1. **Update this doc**: Note the last sync date and any new patterns

## Sync History

| Date       | PR  | Commits | Notes                                |
| ---------- | --- | ------- | ------------------------------------ |
| 2026-01-25 | #22 | 2       | Extension types, router improvements |
| 2027-01-01 |     | 245     | Merge of `beancount/fava` main at `2d6154d4` (see below) |

## Upstream Monitoring

Consider setting up notifications for upstream releases:

1. Watch the [beancount/fava](https://github.com/beancount/fava) repository
1. Review the
   [Fava changelog](https://github.com/beancount/fava/blob/main/CHANGELOG.md)
   periodically
1. Sync quarterly or when significant features are added

## The January 2027 sync

This one was a `git merge` of upstream `main` rather than a series of
cherry-picks: a year of upstream work had rewritten the serialisation, the JSON
API, the filter and date parsers and the journal (now rendered in the frontend),
and those changes only make sense together. If it lands as a merge commit (not
squashed), `git merge-base` with upstream is the merged commit and the next sync
starts from there.

What the merge settled, and what a later sync should expect:

- **Serialisation and JSON** follow upstream: `msgspec` structs, decimals sent
  as strings, errors as RFC 9457 problem details. `simplejson`, `pydantic`,
  `ply` and `markdown2` are no longer dependencies.
- **Kept from rustfava** where upstream has a Beancount-specific equivalent: the
  build backend (`_build_backend.py`, not hatchling), bun instead of npm (so no
  `package-lock.json` and no frontend SBOM), the optional `beangulp` import, the
  ETag on API responses, the returns report.
- **Not carried over**: Python plugins in `contrib/personal_ledger`, because
  rustfava does not run Python plugins that a ledger declares.
- Upstream files that moved are renamed by git (`src/fava` to `src/rustfava`),
  but new upstream files arrive with `fava` imports: rename them, and the
  identifiers rustfava renamed (`FavaLedger`, `FavaAPIError`, `FavaOptions`,
  `FavaExtensionBase`, `FavaPriceMap`, `FavaJSONProvider`).
