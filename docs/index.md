# Documentation registry

This registry defines active v1 guidance. v1.2 is a legacy, supported migration
source for canonical
[Cost Observability v2](https://github.com/smathews13/cost-obs-databricks-v2.0).

## Canonical

| Document | Purpose |
|---|---|
| [README](../README.md) | Product status, supported path, architecture summary, and privacy warning |
| [Deployment guide](deployment-guide.md) | Canonical install, upgrade, rollback, migration, retention, and uninstall guide |
| [Pre-deployment checklist](PRE_DEPLOYMENT_CHECKLIST.md) | Operator readiness checklist |
| [Support runbook](support-runbook.md) | Triage and escalation |
| [Post-deploy smoke check](post-deploy-smoke-check.md) | Release acceptance evidence |
| [Release verification](RELEASE_CHECKS.md) | Runnable maintainer and public-source checks |
| [Architecture source](../cost-obs-architecture.md) | Current runtime/data-flow source |
| [Release notes](../CHANGELOG.md) | Version history |

When another document conflicts with this set, the deployment guide and runtime
tests win.

## Generated artifact status

`client/public/reports/cost-obs-arch-1.2.pdf` and its `static/` copy are retained
release artifacts, not the current architecture source. They report eight
aggregates and a setup-user SQL path. Runtime code and the canonical Markdown
report nine aggregates and service-principal-only SQL.

No PDF generator, editable template, or reproducible render command exists in
this repository. The PDF checksum is release-pinned, so regenerating it by hand
would be unverifiable. This exact drift is documented as a blocker until a
deterministic generator and parity check are added.

## Historical source archive

The following tracked documents are implementation investigations, superseded
plans, or point-in-time measurements. They are retained as historical source
for maintainers, excluded from the customer-safe public stage, and must not be
used as active deployment guidance:

```text
docs/DEPLOYMENT_PLAN.md
docs/INTEGRATION_SCOPE.md
docs/PARALLEL_EXECUTION.md
docs/PERFORMANCE_AUDIT.md
docs/PERFORMANCE_OPTIMIZATION.md
docs/PERFORMANCE_RESULTS.md
docs/QUICK_START_OPTIMIZATION.md
docs/dbsql_cost_architecture.md
docs/dbsql_cost_comparison.md
docs/dbsql_cost_recommendations.md
docs/dbsql_cost_sql_snippets.md
docs/feature_scope_proactive_alerts.md
docs/prpr_reference.sql
EXECUTION_PLAN.md
V2_EXPERT_QUESTIONS.md
```

They remain in place to preserve investigation history. The mirror exclusion
list is the archive boundary; adding one of these files to active navigation
requires reconciling it with the canonical guide first.

## Maintainer references

`MIRROR_SYNC.md`, `CLAUDE.md`, internal deployment scripts, and mirror tooling
are operator-only and intentionally absent from the customer-safe public tree.
