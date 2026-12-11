# v1 release verification

Run checks from a clean checkout of the exact commit to deploy. No browser
automation is part of this gate.

## Maintainer gate

The internal source includes the deterministic release runner:

```bash
bash scripts/release-check.sh --full
```

It runs frozen frontend dependencies, lint, typecheck, unit tests, backend
lint/tests, lock and requirements consistency, shell checks, public-stage
validation, and a byte-for-byte comparison of a clean frontend build with the
committed `static/` artifact.

Live infrastructure tests are opt-in:

```bash
bash scripts/release-check.sh --full --with-external
```

Do not use the external tier in normal CI. It needs explicit credentials and
currently includes live SQL warehouse comparison.

## Public-source equivalent

The public mirror intentionally omits internal release/mirror tooling. Public
contributors can run the source-level equivalent:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev]'
python -m ruff check server
python -m pytest -m 'not (external or integration)' server/tests

cd client
bun install --frozen-lockfile --ignore-scripts
bun run lint
bun run typecheck
bun run test:unit
rm -rf ../.release-static
bun run build:release -- --outDir ../.release-static
diff -qr ../static ../.release-static
cd ..
rm -rf .release-static
```

The project pins Bun in `client/package.json`. Use that version. A different
package manager is not a release-equivalent check.

## Focused documentation contract

For documentation-only changes:

```bash
python -m pytest \
  server/tests/test_docs_contract.py \
  server/tests/test_release4_runtime_docs.py \
  server/tests/test_release_hygiene.py
```

These checks validate local links, canonical repository/support URLs, release
date, nine-aggregate inventory, current settings labels, role/privacy/retention
contracts, stale-document navigation, and the known architecture PDF blocker.

## Post-deploy

After the source gate passes, follow
[post-deploy-smoke-check.md](post-deploy-smoke-check.md). Record the deployed
commit, `RUNNING` state, app URL, readiness, warehouse, aggregate count,
optional degradation, and rollback commit.

The internal repository is the source of truth. Maintainers commit the built
artifact once, push `origin/main`, and run `sync-mirror.sh`. Never push the
public remote manually or rebuild at mirror time.
