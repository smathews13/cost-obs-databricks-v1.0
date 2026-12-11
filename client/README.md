# cost-obs v1 frontend

This directory contains the React 19, TypeScript, Vite, Tailwind, Recharts, and
TanStack Query frontend for Cost Observability v1.

Use the Bun version pinned by `packageManager` in `package.json`.

```bash
bun install --frozen-lockfile
bun run dev
```

Quality checks:

```bash
bun run lint
bun run typecheck
bun run test:unit
bun run build
```

Production Databricks Apps deployments do not build this directory. They serve
the committed root `static/` artifact. Maintainers must run the repository
release gate, which builds in isolation and verifies byte parity before
committing a release.

See the root [README](../README.md), canonical
[deployment guide](../docs/deployment-guide.md), and
[release checks](../docs/RELEASE_CHECKS.md).
