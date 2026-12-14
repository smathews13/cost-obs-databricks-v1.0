"""Setup uses existing app access; missing privileges are instructions, not writes."""

from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from fastapi import BackgroundTasks, HTTPException

from server import access_audit, auth, db
from server.routers import settings, setup


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "app-sp")
    monkeypatch.setattr(setup, "_require_setup_admin", AsyncMock(return_value="admin@example.org"))
    monkeypatch.setattr(setup, "get_catalog_schema", lambda: ("cost-data", "obs"))
    request = MagicMock()
    request.headers = {"x-forwarded-access-token": "unused", "x-forwarded-email": "installer"}
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [setup.grant_catalog_access, setup.grant_sp_system_access])
async def test_repair_only_returns_copyable_statements(admin, repair):
    with (
        patch.object(setup, "get_workspace_client") as client,
        patch.object(db, "get_user_workspace_client") as delegated,
        patch.object(db, "execute_query") as query,
        patch.object(db, "execute_write") as write,
    ):
        result = await repair(admin)
    for operation in (client, delegated, query, write):
        operation.assert_not_called()
    setup._require_setup_admin.assert_awaited_once_with(admin)
    assert not result["ok"] and result["needs_admin"] and result["applied"] == 0
    assert "grantor" in result["message"]
    lines = result["grants_sql"].splitlines()
    assert lines[:3] == [
        "GRANT USE CATALOG ON CATALOG `cost-data` TO `app-sp`;",
        "GRANT USE SCHEMA ON SCHEMA `cost-data`.`obs` TO `app-sp`;",
        "GRANT CREATE TABLE ON SCHEMA `cost-data`.`obs` TO `app-sp`;",
    ]
    if repair is setup.grant_catalog_access:
        assert len(lines) == 3
    else:
        assert "GRANT SELECT ON TABLE `system`.`billing`.`usage` TO `app-sp`;" in lines
        for line in lines[3:]:
            assert line.startswith((
                "GRANT USE CATALOG ON CATALOG `system` ",
                "GRANT USE SCHEMA ON SCHEMA `system`.",
                "GRANT SELECT ON TABLE `system`.",
            ))
            assert line.endswith(" TO `app-sp`;")


def test_manual_sql_quotes_all_identifier_parts_and_requires_principal(monkeypatch):
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "a`b")
    sql = setup._manual_access("c`at", "s`ch", system=True)["sql"]
    assert "ON SCHEMA `c``at`.`s``ch` TO `a``b`;" in sql
    assert all(line.endswith("TO `a``b`;") for line in sql.splitlines())
    monkeypatch.delenv("DATABRICKS_CLIENT_ID")
    assert not setup._manual_access("cat", "sch", system=True)["sql"]
    assert setup._build_fix_sql("cat.sch.table", "a`b").splitlines() == [
        "GRANT USE CATALOG ON CATALOG cat TO `a``b`;",
        "GRANT USE SCHEMA ON SCHEMA cat.sch TO `a``b`;",
        "GRANT SELECT ON TABLE cat.sch.table TO `a``b`;",
    ]


@pytest.mark.asyncio
async def test_storage_creation_only_when_missing(admin):
    with patch.object(setup, "get_workspace_client") as client:
        w = client.return_value
        w.catalogs.get.side_effect = [RuntimeError("CATALOG_NOT_FOUND"), object()]
        w.schemas.get.side_effect = [RuntimeError("Schema not found"), object()]
        assert (await setup.ensure_catalog(admin))["ok"]
        assert (await setup.ensure_schema(admin))["ok"]
        assert w.mock_calls == [
            call.catalogs.get("cost-data"),
            call.catalogs.create(name="cost-data"),
            call.catalogs.get("cost-data"),
            call.schemas.get("cost-data.obs"),
            call.schemas.create(name="obs", catalog_name="cost-data"),
            call.schemas.get("cost-data.obs"),
        ]


@pytest.mark.asyncio
async def test_denied_storage_never_creates_or_claims_success(admin):
    with patch.object(setup, "get_workspace_client") as client:
        w = client.return_value
        w.catalogs.get.side_effect = RuntimeError("PERMISSION_DENIED")
        w.schemas.get.side_effect = RuntimeError("PERMISSION_DENIED: not found")
        for endpoint in (setup.ensure_catalog, setup.ensure_schema, setup.preflight_catalog_endpoint):
            result = await endpoint(admin)
            assert not result["ok"] and "grantor" in result["message"]
            if endpoint is not setup.preflight_catalog_endpoint:
                assert "GRANT USE CATALOG" in result["grants_sql"]
            else:
                assert "grants_sql" not in result
        w.catalogs.create.assert_not_called()
        w.schemas.create.assert_not_called()
        w.api_client.do.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [True, False])
async def test_build_uses_app_identity_and_restores_caller(admin, background, monkeypatch):
    tasks = BackgroundTasks()
    monkeypatch.setattr(setup, "_create_task_state", {"status": "idle"})
    identities = []

    def build(*args, **kwargs):
        identities.append(db._user_token.get())
        return {"__cancelled__": True}

    token = db._user_token.set("caller")
    try:
        with (
            patch.object(setup, "_reconcile_task_state_from_disk"),
            patch.object(setup, "_persist_task_state"),
            patch.object(setup, "_clear_task_cancel"),
            patch.object(setup, "_is_cancel_requested", return_value=False),
            patch.object(setup, "create_materialized_views", side_effect=build),
        ):
            await setup.create_tables(admin, tasks, None, None, background)
            await tasks()
        assert identities == [""]
        assert db._user_token.get() == "caller"
    finally:
        db._user_token.reset(token)


@pytest.mark.asyncio
async def test_bootstrap_audits_new_owner_only(admin, tmp_path, monkeypatch):
    email = "admin@example.org"
    monkeypatch.setattr(auth, "_PROVISIONAL_SETUP_OWNER_FILE", str(tmp_path / "claim"))
    rows = []

    def merge(sql, params):
        if not rows:
            rows.append({"role": "owner", **params})
        return -1

    with (
        patch.object(auth, "require_installer", AsyncMock(return_value=email)),
        patch.object(auth, "_ensure_permissions_table", return_value="permissions"),
        patch("server.db.get_catalog_schema", return_value=("", "")) as target,
        patch("server.db.execute_write", side_effect=merge),
        patch("server.db.execute_query", return_value=rows),
        patch.object(access_audit, "record") as event,
        patch.object(access_audit, "roles_saved") as saved,
    ):
        assert (await setup.bootstrap_admin(admin))["first_claim"]
        assert not (await setup.bootstrap_admin(admin))["first_claim"]
        event.assert_called_once_with("setup_claim", email, "saved", storage="provisional")
        saved.assert_not_called()
        target.return_value = ("catalog", "schema")
        with (
            patch.object(auth, "require_admin", AsyncMock(side_effect=auth.HTTPException(503))),
            patch.object(auth, "request_identity", return_value=email),
        ):
            assert await auth.require_setup_admin(admin) == email
        assert not (await setup.bootstrap_admin(admin))["first_claim"]
        saved.assert_called_once_with(email, {}, [("owner", email)], "bootstrap_admin")


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [True, False])
async def test_workspace_audit_requires_durable_save(admin, tmp_path, monkeypatch, durable):
    monkeypatch.setattr(setup, "SETTINGS_DIR", str(tmp_path))
    (tmp_path / "workspace_filter.json").write_text('{"workspace_ids":["old"]}')
    admin.json = AsyncMock(return_value={"workspace_ids": ["new", "invalid!"]})
    with (
        patch.object(settings, "_load_settings_namespace", return_value=None),
        patch.object(settings, "save_workspace_filter_to_table") as write,
        patch.object(access_audit, "scope_saved") as saved,
    ):
        if durable:
            await setup.save_workspace_filter(admin)
            saved.assert_called_once_with("admin@example.org", ["old"], ["new"], "delta")
        else:
            write.side_effect = RuntimeError("unavailable")
            with pytest.raises(HTTPException) as error:
                await setup.save_workspace_filter(admin)
            assert error.value.status_code == 503
            saved.assert_not_called()
