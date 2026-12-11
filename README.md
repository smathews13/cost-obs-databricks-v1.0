# Cost Observability v1

> **Legacy, supported migration source.** v1.2 remains supported for existing
> deployments and as an input to the canonical
> [Cost Observability v2](https://github.com/smathews13/cost-obs-databricks-v2.0).
> New Labs-oriented deployments should evaluate v2 first.

> **Not official Databricks software.** This field-engineering project is not
> covered by Databricks Support SLAs. See [Support](docs/support-runbook.md) for
> the correct app and platform escalation paths.

[![Release v1.2](https://img.shields.io/badge/release-v1.2-1B3139?style=flat-square)](#release-v12)
[![Deploy to Databricks](https://img.shields.io/badge/Deploy%20to-Databricks-FF3621?style=flat-square&logo=databricks&logoColor=white)](https://accounts.cloud.databricks.com/select-workspace?destination_url=/apps/install?repo_url=https://github.com/smathews13/cost-obs-databricks-v1.0)

Cost Observability v1 is a FastAPI and React Databricks App for account-level
DBU cost analysis, chargeback, tagging, anomaly review, SQL warehouse
optimization, and optional AWS, Azure, or Google Cloud actual-cost reporting.

## Documentation

- [Canonical deployment, upgrade, rollback, and uninstall guide](docs/deployment-guide.md)
- [Documentation registry](docs/index.md)
- [Pre-deployment checklist](docs/PRE_DEPLOYMENT_CHECKLIST.md)
- [Operator support runbook](docs/support-runbook.md)
- [Release verification](docs/RELEASE_CHECKS.md)
- [Architecture source](cost-obs-architecture.md)
- [Release notes](CHANGELOG.md)

The canonical public repository is
[`smathews13/cost-obs-databricks-v1.0`](https://github.com/smathews13/cost-obs-databricks-v1.0).
Use that URL directly in deployment instructions and support links.

## Supported deployment model

**Deploy from Git is the supported primary path for v1.** The backup
Declarative Automation Bundle exists only for a workspace where Git deployment
is unavailable. A normal Git redeploy keeps the app resource and service
principal, so existing grants and app-managed data remain in place.

Minimum prerequisites:

- Databricks Apps and Unity Catalog
- a dedicated catalog and schema for app-managed Delta tables
- `SELECT` on `system.billing.usage` and `system.billing.list_prices`
- a bound SQL warehouse resource named `sql-warehouse` with `CAN_USE`
- workspace and metastore administrators available for setup

v1 does **not** require Lakebase. Durable settings, roles, refresh state, caches,
and nine cost aggregates are stored in the configured Unity Catalog location.
A Serverless **Large** warehouse is the runtime recommendation for the app's
parallel query bundles; smaller warehouses can work for low-volume evaluation
but may time out during initial build or concurrent tab loads.

See the [deployment guide](docs/deployment-guide.md) for exact grants, optional
sources, verification, rollback, cleanup, and migration guidance.

## Architecture and data handling

All dashboard and setup SQL runs as the app service principal through the bound
warehouse. Databricks Apps authenticates browser sessions; the forwarded user
identity is used for in-app role checks, not SQL execution.

The app manages nine Delta aggregates:

1. `daily_usage_summary`
2. `daily_product_breakdown`
3. `daily_workspace_breakdown`
4. `sql_tool_attribution`
5. `daily_query_stats`
6. `dbsql_cost_per_query`
7. `daily_tag_summary`
8. `daily_tag_coverage_summary`
9. `daily_apps_summary`

The default aggregate history window is 180 days and can be changed to 365,
730, or 1,095 days. Interactive API requests remain limited to six calendar
months. The per-query aggregate stores user identity and SQL statement text
from `system.query.history`; this is sensitive data. v1 has no global UI
masking mode, and export anonymization does not redact on-screen or stored
query text. Restrict Databricks App access and Unity Catalog access accordingly.

Databricks App ACLs decide who can open the app. In-app roles do not replace
those ACLs: authenticated users not explicitly listed receive the Consumer
role, which can view dashboards, while Admins can mutate settings, roles,
sources, alerts, and managed data. The Owner is an Admin and cannot be demoted.

## Release

<a id="release-v12"></a>
## v1.2 — 2026-08-27

v1.2 is the final documented legacy line and the supported source for migration
to v2. Redeploying from Git upgrades v1.0 or v1.1 without a separate data
migration; setup builds any missing aggregate tables.

Run the documented checks before releasing:

```bash
bash scripts/release-check.sh --full
```

The internal repository is the source of truth. Maintainers commit the
pre-built `static/` artifact, push internal `origin/main`, and then run
`sync-mirror.sh`. Do not rebuild during mirror publication or push the public
remote directly.
