# Cost Observability v1 deployment guide

This is the canonical operator guide for v1.2, released **2026-08-27**.
v1 is a legacy but supported deployment and migration source. For new
Labs-oriented installations, start with
[Cost Observability v2](https://github.com/smathews13/cost-obs-databricks-v2.0).

## Support boundary

Deploy from Git is v1's supported primary path. The backup DAB is a recovery
option when Git deployment is unavailable; it is not the normal install or
upgrade mechanism.

This app is field-engineering software, not an official Databricks product and
not covered by Databricks Support SLAs. Report app defects in the canonical
[v1 issue tracker](https://github.com/smathews13/cost-obs-databricks-v1.0/issues).
Engage your Databricks account team for deployment help. Open a Databricks
Support case only for a Databricks platform problem that also reproduces
independently of this app.

## Prerequisites

### Required

- A Databricks workspace with Apps and Unity Catalog enabled.
- A workspace administrator who can create the app and bind a SQL warehouse.
- A metastore administrator who can grant the app service principal access to
  Unity Catalog system tables.
- `SELECT` on `system.billing.usage` and `system.billing.list_prices`.
- A dedicated Unity Catalog catalog and schema for the app's managed tables.
  Do not use the reserved `main.cost_obs` target.
- A SQL warehouse bound with resource key `sql-warehouse` and `CAN_USE`.

Lakebase is **not** a v1 prerequisite. v1 persists roles, settings, refresh
history, caches, and aggregates in Delta tables in the configured catalog and
schema.

### Warehouse sizing

Use a Serverless **Large** SQL warehouse for production. The backend can issue
14 or more parallel statements during bundle loads and initial aggregate
creation. Serverless Medium or smaller can be adequate for a low-volume
evaluation, but it is below the runtime recommendation and is more likely to
hit cold-start or concurrent-query timeouts. Pro or Classic warehouses work,
with slower startup and rebuild behavior.

The app binds an existing warehouse; uninstalling the app does not delete it.

### Optional sources

Optional grants enable additional views:

- `system.query.history`: SQL attribution, statement previews, and rightsizing
- `system.compute.clusters`: compute names and breakdowns
- `system.compute.warehouses` and `system.compute.warehouse_events`: warehouse
  metadata and optimization signals
- `system.lakeflow.jobs`, `system.lakeflow.pipelines`, and
  `system.lakeflow.job_run_timeline`: workflow names and KPIs
- `system.serving.served_entities`: model-serving metadata
- `system.access.workspaces_latest`: human-readable workspace names
- `system.billing.account_prices`: optional account-price mode where available

AWS CUR 2.0, Azure Cost Management Export, and Google Cloud Billing Export are
optional. Without them, the Cloud Costs view still shows Databricks usage but
does not claim cloud-currency actuals.

## Install from Git

1. In the workspace, open **Apps** and choose **Create app**.
2. Select the Git repository source. If that option is absent, a workspace
   administrator must enable the relevant Apps Git deployment preview.
3. Use the canonical repository:

   ```text
   https://github.com/smathews13/cost-obs-databricks-v1.0
   ```

4. Select branch `main` and create an app such as `cost-observability`.
5. In the app's **Resources**, add the production SQL warehouse:
   - permission: **Can use**
   - resource key: `sql-warehouse`
6. Do not add a SQL user-authorization scope. SQL execution is
   service-principal-only.
7. Deploy and wait for the app status to become **Running**.

Deployment installs Python dependencies, starts FastAPI, and serves the
committed `static/` frontend. It does not install frontend dependencies or
build the browser bundle.

## First-run setup

Open the app as the original app creator (or the operator named in
`INSTALLER_EMAIL`). First-run setup verifies the signed-in identity with
the forwarded user OAuth token. A temporary installer claim only authorizes
setup; it is not report access. Keep the app behind the Databricks Apps
proxy. Complete the setup wizard:

1. Select a dedicated catalog and schema. Ask the owner to create missing
   storage if the app does not already have permission to do so.
2. Review readiness for the bound warehouse and core system tables.
3. Copy the generated grant SQL and run it as the indicated metastore
   administrator. The SQL targets the current app service principal.
4. Re-check readiness.
5. Build the managed tables.
6. Select the allowed workspace pool if it was not supplied at deployment.

The app creates nine aggregates:

- `daily_usage_summary`
- `daily_product_breakdown`
- `daily_workspace_breakdown`
- `sql_tool_attribution`
- `daily_query_stats`
- `dbsql_cost_per_query`
- `daily_tag_summary`
- `daily_tag_coverage_summary`
- `daily_apps_summary`

The app also creates durable state/cache tables in the same schema. The
dashboard uses live fallbacks where implemented while optional aggregates are
building or unavailable.

After setup, ongoing access repair is under **Settings → Identity &
Permissions**; table status, refresh, rebuild, and cleanup are under
**Settings → Data & tables**.

## Deployment-time overrides

The setup wizard is preferred. Set these only when the deployment must be
preconfigured:

| Variable | Purpose |
|---|---|
| `COST_OBS_CATALOG` | Dedicated app-managed catalog |
| `COST_OBS_SCHEMA` | Dedicated app-managed schema |
| `COST_OBS_WORKSPACES` | Comma-separated allowed workspace IDs |
| `AWS_COST_CATALOG`, `AWS_COST_SCHEMA` | AWS `actuals_gold` location |
| `AZURE_COST_CATALOG`, `AZURE_COST_SCHEMA` | Azure `actuals_gold` location |
| `GCP_COST_CATALOG`, `GCP_COST_SCHEMA`, `GCP_COST_TABLE` | Raw standard Google Cloud Billing export exposed through BigQuery federation |
| `COST_OBS_FEEDBACK_GITHUB_URL` | Optional HTTPS GitHub issue-form override |

Environment changes require a redeploy. Never commit customer identifiers,
workspace IDs, tokens, credentials, webhook secrets, or personal support
targets.

## Access model

Two independent authorization layers apply:

1. **Databricks App ACLs** determine who can open the app. Manage these in the
   Databricks Apps resource permissions.
2. **In-app roles** determine who can see reports and change settings.
   - **Consumer:** view dashboards and basic settings information.
   - **Admin:** Consumer access plus shared settings, role, source, alert,
     rebuild, setup, and experimental mutations.
   - **Owner:** the durable initial Admin; cannot be demoted or removed.

Unlisted users are restricted. Before upgrading, verify the Owner and
explicitly enroll the approved audience in **Settings → Identity & Permissions**.
Removing the in-app role denies subsequent report requests. Remove the
Databricks App ACL separately to deny launch. An unavailable role store
does not confer report access.

All warehouse SQL runs as the app service principal. User identity forwarded by
Databricks Apps is used for application authorization only. A Consumer can
see the deployment's entire configured scope, potentially the whole account.
Do not rely on dashboard filters to separate different audiences.

The app does not grant itself privileges or enable system schemas on startup.
Have an authorized operator apply the scoped setup SQL and use the warehouse
permissions UI for `CAN USE`. Review inherited access on existing installations;
the app does not revoke customer-managed grants.

Search application logs for `cost_obs.access_change` to review role and
workspace-scope saves and denied writes. These events use keyed aliases,
not raw identities or workspace IDs. A stable `COST_OBS_MASKING_KEY` from
secret management preserves correlation across app credential rotations.
Without either key, aliases collapse to a generic masked label. Forward logs
to a restricted, retained destination; they are not an immutable ledger.

## Privacy and data classification

Treat the app as sensitive cost and operational telemetry:

- billing identity fields can contain employee or service-principal names;
- `dbsql_cost_per_query` stores `executed_by` and full `statement_text` from
  `system.query.history`;
- statement text can contain literals, object names, comments, and business
  context;
- optional SCIM enrichment exposes group membership;
- optional cloud exports contain account and infrastructure metadata.

Consumer report responses mask recognized identities and SQL previews before
display or client export. Admins may still see original values. Masking does
not change managed Delta tables or previously downloaded files. Limit
Databricks App ACLs, warehouse access, and Unity Catalog access to approved
users. Do not share the app-managed schema broadly.

## Retention

- Aggregate and per-query history defaults to **180 days**.
- Admins can choose 180, 365, 730, or 1,095 days in the refresh schedule.
  Changing the window triggers a full rebuild.
- Interactive API date ranges are capped at **six calendar months**, even when
  more aggregate history is retained.
- In-process SQL cache entries expire after two hours. Shared response-cache
  rows carry endpoint-specific expirations and are deleted opportunistically.
- Settings, roles, source configuration, and refresh history persist until an
  administrator changes them or the app-managed schema is removed.
- Source system tables and cloud exports follow their own platform retention;
  v1 does not alter source retention.

There is no automated legal hold or independent backup of app-managed state.
If those are required, back up the dedicated schema through your normal Unity
Catalog/Delta controls before upgrade or uninstall.

## Verify the release and deployment

Before deploying a commit, run from a clean source checkout:

```bash
bash scripts/release-check.sh --full
```

After deployment, use the runnable API and UI checks in
[post-deploy-smoke-check.md](post-deploy-smoke-check.md). At minimum, verify:

- Apps reports `RUNNING`;
- `/api/health` responds;
- readiness reports the warehouse and core tables ready;
- the DBU Overview contains expected nonzero account data;
- optional missing grants show unavailable states rather than fabricated zeroes.

## Upgrade v1

For v1.0 or v1.1:

1. Record the deployed commit and current app-managed catalog/schema.
2. Run the full release gate on the target commit.
3. Redeploy the existing app from Git.
4. Complete the post-deploy smoke check.
5. Build any newly introduced aggregates from **Settings → Data & tables**.

Do not delete and recreate the app for a normal upgrade; recreation changes the
service principal and requires new grants.

## Roll back v1

Rollback changes code, not source-system data:

1. Preserve the failing deployment's commit and logs.
2. Point the Git deployment at a tested rollback branch containing the previous
   known-good commit, or revert the release commit on the deployment branch.
3. Redeploy the existing app resource so its service principal remains stable.
4. Run the smoke check.

App-managed tables are shared across v1 deployments. A rollback is safe only
when the older code supports the current table shapes. If a release changed
managed schemas, restore the dedicated schema backup or rebuild aggregates from
system tables. Settings and role changes made after the backup are not restored
by a code rollback.

## Migrate to v2

v2 is the canonical product line. Start with the
[v2 repository and deployment documentation](https://github.com/smathews13/cost-obs-databricks-v2.0).
Treat migration as a separate deployment:

1. Keep v1 running and record its catalog/schema and selected history window.
2. Deploy v2 using its documented fresh/upgrade path.
3. Run the v2 migration validation and compare row counts/cost totals.
4. Cut users over only after data, roles, optional integrations, and rollback
   criteria pass.
5. Retain v1 read-only for the agreed rollback window, then uninstall it.

Do not point v1 at Lakebase or assume its Delta settings become v2 state
without the v2 migration tooling.

## Uninstall and cleanup

Deleting the Databricks App stops the runtime but intentionally leaves data and
external resources. After the rollback window:

1. Remove user access from the Databricks App and delete the app resource.
2. Drop the dedicated app schema, or explicitly drop all nine aggregates,
   app state/cache tables, and generated unified/source-row views.
3. Revoke the deleted service principal's system-table, catalog/schema, and
   warehouse grants where they remain visible.
4. Delete any app-specific Delta Share/recipient configuration created for
   cross-workspace aggregates.
5. Remove app-specific environment variables and secrets.
6. Keep or delete the bound SQL warehouse according to its ownership; v1 does
   not own or automatically remove a pre-existing warehouse.
7. Retain cloud billing exports unless they were created solely for this app.

Dropping app-managed aggregates does not delete Databricks system-table data.

## Known limitations

- Legacy line; new feature development targets v2.
- No Lakebase storage in v1.
- No global UI masking for user identities or SQL statement text.
- In-app roles do not restrict who can launch the app.
- Interactive date ranges are limited to six calendar months.
- Refresh, reports, and alerts rely on the app process; sleeping/restarting the
  app can defer scheduled work.
- Account-price support depends on availability of
  `system.billing.account_prices`.
- Optional source grants can make individual tabs partially unavailable.
- Cross-workspace shared aggregates require compatible table contracts.
- The checked-in architecture PDF cannot currently be regenerated
  deterministically. It reports eight aggregates and a setup-user SQL path,
  while the canonical Markdown and runtime report nine aggregates and
  service-principal-only SQL. No PDF generator or source template is present,
  so the PDF remains an explicitly stale release artifact until a reproducible
  generator is added.

## Backup DAB

Use the `backup` target only when Deploy from Git is unavailable:

```bash
databricks bundle validate --strict -t backup --profile <profile> \
  --var "warehouse_id=<warehouse-id>,catalog=<catalog>,schema=<schema>"

databricks bundle deploy -t backup --profile <profile> \
  --var "warehouse_id=<warehouse-id>,catalog=<catalog>,schema=<schema>"

databricks bundle run cost_obs_backup -t backup --profile <profile> \
  --var "warehouse_id=<warehouse-id>,catalog=<catalog>,schema=<schema>"
```

The backup app receives a different service principal. Apply the generated
grants to that principal and keep its app name separate from the Git-managed
app.
