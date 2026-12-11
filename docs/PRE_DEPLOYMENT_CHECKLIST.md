# v1 pre-deployment checklist

Use this checklist with the canonical
[deployment guide](deployment-guide.md). v1 is a legacy, supported migration
source; evaluate [v2](https://github.com/smathews13/cost-obs-databricks-v2.0)
for new installations.

## Release source

- [ ] Public source is
      `https://github.com/smathews13/cost-obs-databricks-v1.0`, branch `main`.
- [ ] The target commit passed `bash scripts/release-check.sh --full`.
- [ ] The committed `static/` artifact belongs to that commit.
- [ ] A rollback commit or branch is recorded.

## Platform prerequisites

- [ ] Databricks Apps is enabled.
- [ ] Unity Catalog is enabled.
- [ ] `system.billing.usage` is readable by a metastore administrator.
- [ ] `system.billing.list_prices` is readable by a metastore administrator.
- [ ] A dedicated app catalog/schema is selected; it is not `main.cost_obs`.
- [ ] A Serverless Large warehouse is available for production.
- [ ] A workspace administrator can create/configure the app.
- [ ] A metastore administrator can run the generated grants.

Lakebase is not required. Compute metadata, query history, Lakeflow, model
serving, workspace-name tables, and cloud billing exports are optional.

## Data and privacy review

- [ ] App access is limited with Databricks App ACLs.
- [ ] Reviewers understand that in-app Consumers can view dashboards and that
      in-app roles do not grant/revoke the Databricks App ACL.
- [ ] Reviewers approve storage of billing identities and SQL statement text in
      the dedicated schema.
- [ ] The selected history window is approved: 180 days by default, optionally
      365, 730, or 1,095.
- [ ] Catalog/schema access is limited to approved operators.
- [ ] No customer IDs, credentials, webhook secrets, or personal support
      targets are committed.

## Optional integrations

- [ ] Grant `system.query.history` only if SQL attribution and statement
      previews are approved.
- [ ] Grant compute, warehouse, Lakeflow, serving, and workspace-name tables
      only for the features required.
- [ ] Validate AWS/Azure/GCP actual-cost exports independently before enabling
      them.
- [ ] Confirm cloud-export retention and permissions outside this app.

## Deployment

- [ ] Create or update the existing Databricks App from Git.
- [ ] Bind the warehouse as `sql-warehouse` with **Can use**.
- [ ] Do not add a SQL user-authorization scope.
- [ ] Deploy and wait for `RUNNING`.
- [ ] Complete the setup wizard with the dedicated catalog/schema.
- [ ] Run the generated service-principal grants as the indicated
      administrator.
- [ ] Build all nine aggregates.
- [ ] Configure the allowed workspace pool.

## Acceptance

- [ ] Run [the post-deploy smoke check](post-deploy-smoke-check.md).
- [ ] Core readiness passes.
- [ ] DBU Overview shows expected account activity.
- [ ] Optional missing grants show unavailable states, not false zeroes.
- [ ] Admin and Consumer behavior matches the documented access model.
- [ ] The deployed commit, app URL, catalog/schema, warehouse, and verifier are
      recorded.
