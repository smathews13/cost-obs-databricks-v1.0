# v1 post-deploy smoke check

Record one outcome: **pass**, **degraded-acceptable** (only approved optional
sources unavailable), or **blocked**.

## 1. Confirm the deployed App

```bash
databricks apps get <app-name> --profile <profile> -o json
```

Pass:

- `app_status.state` is `RUNNING`;
- the returned URL is the expected app;
- deployment metadata points to the intended commit.

If OAuth authentication is available, inspect startup errors with:

```bash
databricks apps logs <app-name> --profile <profile>
```

## 2. Run authenticated health checks

Open the App through Databricks Apps so the platform supplies the trusted
session identity. Check:

- `GET /api/health`
- `GET /api/setup/readiness?refresh=true`
- `GET /api/settings/auth-status`

Pass:

- health is successful;
- core readiness is ready;
- warehouse access is granted;
- both core billing tables are granted;
- auth mode is service principal.

Do not pass forged `X-Forwarded-*` headers from an unauthenticated client. They
are not a substitute for the Databricks Apps authentication boundary.

## 3. Verify data

1. Open DBU Overview for the last complete 30 days.
2. Compare total usage/cost with a bounded query against
   `system.billing.usage`.
3. Confirm workspace filtering excludes a known out-of-scope workspace.
4. Confirm a missing optional grant displays unavailable, not zero.
5. If query history is approved, verify the SQL tab and acknowledge that it
   displays identity and statement previews.

## 4. Verify managed data

Under **Settings → Data & tables**:

- all nine aggregates are listed;
- the last successful refresh is current;
- the configured retention window is expected;
- no rebuild is still running or partially failed.

Under **Settings → Identity & Permissions**:

- the Owner is an Admin;
- at least one Admin remains;
- a Consumer can view but cannot perform an Admin mutation;
- App ACL membership matches the intended audience.

## 5. Exercise a non-destructive refresh

Refresh one dashboard tab. Pass when the tab refetches without triggering a
full aggregate rebuild. Do not execute the destructive drop endpoint during a
smoke test.

## 6. Record evidence

```text
v1 post-deploy result: pass | degraded-acceptable | blocked
App:
App URL:
Cloud / region:
Commit:
Checked by / date:
Readiness:
Warehouse:
Managed catalog.schema:
Aggregate count: 9
Optional unavailable sources:
Rollback commit:
Notes / request IDs:
```

A blocked check requires rollback or remediation before users are directed to
the release. Follow the [support runbook](support-runbook.md).
