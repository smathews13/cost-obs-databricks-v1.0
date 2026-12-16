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

## How v1 works

![v1 request and refresh paths from the dashboard and scheduler through FastAPI and the SQL warehouse to Unity Catalog and Delta](docs/images/architecture.svg)

The app reads common summaries from nine Delta aggregates. For details and
fallback queries it reads system tables through the same SQL warehouse.
Scheduled refreshes update the aggregates incrementally. No Lakebase instance
is required. See the [architecture guide](cost-obs-architecture.md).

## Explore spend

These previews use the v1 React components with synthetic data, not a live workspace.

**Check the scope.** Compare total spend and DBUs with the daily average.
The workspace count tells you how many workspaces the totals cover.

![Spend summary for six example workspaces over 45 days](docs/images/kpi.png)

**Investigate a change.** The calendar highlights the largest day-over-day
changes. Switch to Table to compare dollar amounts, then narrow the date and
workspace filters to investigate the workloads behind a spike.

![Spend calendar showing a 31% increase on December 10 followed by a 19% decrease](docs/images/calendar.png)

## Documentation

- [Canonical deployment, upgrade, rollback, and uninstall guide](docs/deployment-guide.md)
- [Documentation registry](docs/index.md)
- [Pre-deployment checklist](docs/PRE_DEPLOYMENT_CHECKLIST.md)
- [Post-deployment smoke check](docs/post-deploy-smoke-check.md)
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

**Before updating an existing deployment**, confirm the Owner can sign in
and explicitly assign Consumer or Admin to everyone authorized for the
deployment's full reporting scope. Unlisted users can open the app but
cannot read dashboards. See [access and privacy](docs/deployment-guide.md#access-model)
for setup requirements, masking, and audit logging.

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
from `system.query.history`. Consumer responses mask recognized identities and
SQL text. Admins and direct readers of Delta tables may see the originals.
Restrict Unity Catalog access independently.

## Access and recovery — updated 2026-12-16

- App `CAN_USE` allows launch only. Consumers see the full configured reporting
  scope, potentially the whole account. Admins manage roles, sources, settings
  and data. The Owner remains an Admin.
- First-run setup verifies the original app creator or the installer specified
  by `INSTALLER_EMAIL` using the forwarded OAuth token. A temporary claim
  permits setup only. Keep the app behind the Databricks Apps proxy.
- Choose the workspace pool during initial setup. An empty selection means
  **all workspaces**. `COST_OBS_WORKSPACES` overrides the saved selection.
  If the Delta save fails, retry before completing setup.
- The app does not grant itself permissions on startup. An authorized
  operator runs the SQL shown in
  **Settings → Identity & Permissions** and grants warehouse access separately.
- Look for `cost_obs.access_change` in application logs. `setup_claim` is
  temporary; `bootstrap_admin` records the confirmed owner grant. Reopening
  setup does not count as another grant. Role and workspace changes and
  denied writes use masked identifiers.
- During a temporary access-check failure the app hides reports and retries
  once. Recovery preserves the current tab and drafts. Denial clears the session.
  SQL reports distinguish unsupported shared data from a failed query.

## HTTP auditing and OpenTelemetry

Every HTTP request reaching the application produces a `cost_obs.api_access`
completion event in the application logs. This includes documented and hidden
routes, health checks, preflight requests, denied calls and errors. Match the
response `X-Request-ID` to `request_id` in the audit event and any related
`cost_obs.access_change` events. Events use route templates and masked actors,
not raw URLs, headers, request bodies or SQL.

Local auditing needs no collector. For optional OTLP/HTTP export of access
logs, traces and metrics, set `OTEL_EXPORTER_OTLP_ENDPOINT` to your approved
HTTPS collector base URL (without `/v1/traces`) and redeploy. Supply any
`OTEL_EXPORTER_OTLP_HEADERS` through secret management. Trace sampling and
`OTEL_SDK_DISABLED=true` do not turn off local auditing. Verify a health
request by its request ID before relying on the collector.

These are application logs, not an immutable audit store. Configure retention
and restricted access downstream. Requests stopped by the platform before
they reach the app require platform logs.

## Release

<a id="release-v12"></a>
## v1.2 — 2026-08-27

v1.2 is the final documented legacy line and the supported source for migration
to v2. Redeploying from Git upgrades v1.0 or v1.1 without a separate data
migration; setup builds any missing aggregate tables.

After a Git redeploy, confirm the Owner can sign in, a Consumer can view
masked reports, and an unlisted user cannot open dashboards. Compare spend
for a known date range and workspace against billing records. Historical
list-price calculations use the price effective when usage occurred.

The public release includes the prebuilt frontend. Customers do not need
the internal release tooling. Maintainers run
`bash scripts/release-check.sh --full` in the internal checkout and publish from committed `main` with
`bash sync-mirror.sh`; never push directly to the public mirror.

## License

cost-obs is released under the Databricks License; see [LICENSE](LICENSE).
