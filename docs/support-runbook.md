# Cost Observability v1 support runbook

v1 is a legacy, supported migration source. This runbook covers existing v1.2
deployments; new feature work and Labs packaging target
[v2](https://github.com/smathews13/cost-obs-databricks-v2.0).

## Where to get help

1. **App defect or documentation issue:** use the canonical
   [GitHub issue tracker](https://github.com/smathews13/cost-obs-databricks-v1.0/issues).
2. **Deployment/configuration help:** contact your Databricks account team.
3. **Databricks platform incident:** open a Databricks Support case only after
   the warehouse, Apps, Unity Catalog, or system-table problem reproduces
   independently of cost-obs.

The app is not official Databricks software and has no Databricks Support SLA.
Include the v1.2 version, deployed commit, cloud, workspace region, failing
route, `X-Request-ID`, and redacted error in an escalation. Never attach SQL
statement text, user identities, tokens, credentials, or raw cloud exports to a
public issue.

## First response

1. Confirm the Databricks App reports `RUNNING`.
2. Record the deployed commit from the app's deployment metadata.
3. Check `GET /api/health`.
4. As an app Admin, check `GET /api/setup/readiness?refresh=true`.
5. Open **Settings → Identity & Permissions** for grant remediation.
6. Open **Settings → Data & tables** for aggregate status and rebuild history.
7. Preserve the request ID and server logs before redeploying.

All SQL runs as the app service principal. Apply grants to the principal shown
by the current deployment, not to an end user or a deleted app's principal.

## Core readiness fails

Symptoms: empty dashboard, unavailable core cards, `not_ready`, or warehouse
access failure.

1. Verify the app resource key is exactly `sql-warehouse`.
2. In the SQL warehouse permissions, verify the current app service principal
   has `CAN_USE`.
3. In **Identity & Permissions**, copy the generated grant SQL.
4. Run it as the indicated metastore administrator.
5. Re-run `GET /api/setup/readiness?refresh=true`.
6. Run `GET /api/debug/run` as an app Admin if readiness remains degraded.

A missing optional grant should produce an unavailable state, not a fabricated
zero. Do not treat an optional-table warning as a core outage.

## Data is empty or unexpectedly zero

1. Confirm the selected date range has source activity and ends yesterday or
   earlier.
2. Confirm the saved workspace pool includes the affected workspace.
3. Compare a bounded source query against `system.billing.usage`.
4. Check whether a local/shared source filter is active.
5. Check aggregate freshness under **Data & tables**.
6. Rebuild only after source access and scope are correct.

The interactive API accepts at most six calendar months. A longer retained
aggregate window does not increase that request limit.

## SQL, Optimize, or KPI data is unavailable

Check optional grants:

- SQL attribution and statement previews: `system.query.history`
- warehouse metadata: `system.compute.warehouses`
- idle/optimization signals: `system.compute.warehouse_events`
- workflow KPIs: `system.lakeflow.job_run_timeline`
- model-serving counts: `system.serving.served_entities`

Grant only the data approved for the deployment. Query history includes
identity and full statement text and should be treated as sensitive.

## Aggregate build or refresh fails

1. Verify the warehouse is Serverless Large or otherwise sized for the app's
   parallel workload.
2. Verify the service principal has catalog/schema use, table create/modify,
   and source select privileges shown by the generated grant bundle.
3. Check **Data & tables** for the exact failed table.
4. Retry a full rebuild after correcting access or warehouse capacity.
5. If a rollback is required, follow the
   [deployment guide](deployment-guide.md#roll-back-v1).

Nine aggregates are expected. A status that reports eight is stale
documentation or an incomplete deployment.

## Roles or access appear wrong

Databricks App ACLs and in-app roles are different:

- App ACLs decide who can launch the app.
- Consumers can view dashboards.
- Admins can mutate settings, roles, sources, alerts, and managed data.
- Unlisted users are restricted. Assign Consumer explicitly for dashboard access.
- The Owner remains an Admin and cannot be removed or demoted.

Removing a Consumer from the in-app list denies new report requests.
Change the Databricks App ACL separately to deny launch.

If role storage is unavailable, reports and administrative mutations fail closed. Repair
the app-managed schema instead of bypassing authorization.

## Clear or rebuild data safely

Normal recovery uses **Settings → Data & tables**.

- A tab refresh calls `POST /api/cache/clear`; it does not rebuild aggregates.
- A full rebuild recreates all nine aggregates from governed source tables.
- The destructive aggregate endpoint is
  `DELETE /api/setup/drop-materialized-views` and requires the authenticated
  app setup/Admin authorization path. There is no separate service-account
  token endpoint.

Do not call the destructive endpoint to fix a missing grant. Aggregates are
reconstructable, but roles, settings, source configuration, and refresh history
are separate state tables and are not restored by rebuilding aggregates.

## Privacy or suspected exposure

1. Remove affected users/groups from the Databricks App ACL.
2. Preserve private audit evidence; do not post it publicly.
3. Identify whether the exposure includes `executed_by`, `statement_text`,
   group membership, cloud-export metadata, or credentials.
4. Revoke affected grants and rotate any exposed secret outside the app.
5. Follow the organization's incident process.

v1 export anonymization does not redact on-screen or Delta-stored query text.
There is no global masking switch.

## Rollback, migration, and uninstall

- Roll back by redeploying the existing app resource from a tested prior commit
  so the service principal remains stable.
- Migrate using the canonical
  [v2 repository](https://github.com/smathews13/cost-obs-databricks-v2.0);
  validate data before cutting users over.
- Uninstall using the explicit cleanup checklist in the
  [deployment guide](deployment-guide.md#uninstall-and-cleanup). Deleting the
  App alone does not remove its Unity Catalog data or bound warehouse.

## API reference

| Endpoint | Purpose |
|---|---|
| `GET /api/health` | Basic app health |
| `GET /api/setup/readiness?refresh=true` | Live warehouse and source readiness |
| `GET /api/settings/auth-status` | Supported service-principal auth mode |
| `GET /api/debug/run` | Admin diagnostics |
| `POST /api/cache/clear` | Scoped dashboard cache clear |
| `POST /api/settings/refresh-mvs` | Queue aggregate refresh/rebuild |
| `DELETE /api/setup/drop-materialized-views` | Admin-only aggregate cleanup |
