from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers

import server
from server import auth, db
from server.routers import health, settings, user


@pytest.fixture(autouse=True)
def managed_app(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "test-app")
    monkeypatch.delenv("INSTALLER_EMAIL", raising=False)
    monkeypatch.setattr(db, "validate_app_storage_target", lambda *_: None)
    monkeypatch.setattr(db, "read_dbfs_setup_complete", lambda: False)
    monkeypatch.setattr("server.routers.setup.SETUP_DONE_FILE", str(tmp_path / "done.json"))
    monkeypatch.setattr(auth, "_PROVISIONAL_SETUP_OWNER_FILE", str(tmp_path / "owner.json"))


def request(email="viewer@example.com", *extra):
    return SimpleNamespace(headers=Headers(raw=[(b"x-forwarded-email", email.encode()), *extra]))


@pytest.mark.parametrize("email", ["", "not-email", "a@b,c@d", "a@b c", "a@b@c"])
def test_malformed_identity_is_refused(email):
    with pytest.raises(HTTPException) as error:
        auth.request_identity(request(email))
    assert error.value.status_code == 401


def test_proxy_headers_are_unambiguous_and_only_trusted_in_apps(monkeypatch):
    token = (b"x-forwarded-access-token", b"test")
    valid = request("Viewer@Example.com", token)
    assert auth.request_identity(valid) == "viewer@example.com"
    assert auth.trusted_request_token(valid) == "test"
    assert not auth.trusted_request_token(request("a@b", token, token))
    duplicate = request("a@b", token, (b"x-forwarded-email", b"a@b"))
    assert not auth.trusted_request_token(duplicate)
    with pytest.raises(HTTPException):
        auth.request_identity(duplicate)
    monkeypatch.setenv("COST_OBS_ENV", "local")
    monkeypatch.setenv("COST_OBS_LOCAL_USER", "dev@example.com")
    assert auth.request_identity(valid) == "viewer@example.com"
    monkeypatch.delenv("DATABRICKS_APP_NAME")
    assert auth.request_identity(valid) == "dev@example.com"
    assert not auth.trusted_request_token(valid)


@pytest.mark.asyncio
async def test_me_tracks_durable_changes_without_stale_or_implicit_access(monkeypatch):
    owner = {"role": "owner", "email": "owner@example.com"}
    viewer = {"role": "consumer", "email": "Viewer@Example.com"}
    admin = dict(viewer, role="admin")
    query = Mock(side_effect=[[owner, admin], [owner, viewer], [owner], [], RuntimeError()])
    monkeypatch.setattr(db, "execute_query", query)
    monkeypatch.setattr(db, "execute_write", lambda *_: pytest.fail("role read wrote to storage"))
    for expected in ("admin", "consumer", "restricted", "restricted", "restricted"):
        me = await user.get_current_user(request())
        assert me["role"] == expected
        assert me["capabilities"]["can_view_dashboards"] == (expected != "restricted")
    assert query.call_count == 5
    assert all(call.kwargs["no_cache"] for call in query.call_args_list)
    assert user.get_role_capabilities("unknown") == user.get_role_capabilities("restricted")


@pytest.mark.asyncio
async def test_only_original_creator_can_claim_before_storage(monkeypatch):
    app = SimpleNamespace(creator="Installer@Example.com", updater="viewer@example.com")
    client = SimpleNamespace(apps=SimpleNamespace(get=lambda _: app))
    monkeypatch.setattr(db, "get_workspace_client", lambda: client)
    monkeypatch.setattr(db, "get_catalog_schema", lambda: ("", ""))

    async def verified(req):
        return auth.request_identity(req)

    monkeypatch.setattr(auth, "resolve_verified_apps_identity", verified)
    with pytest.raises(HTTPException) as error:
        await auth.bootstrap_admin_atomic(request())
    assert error.value.status_code == 403
    assert auth._read_provisional_setup_owner() is None
    installer = request("installer@example.com")
    assert await auth.bootstrap_admin_atomic(installer) == ("installer@example.com", True)
    assert await auth.require_setup_admin(installer) == "installer@example.com"
    assert await auth.get_user_role(installer) == "restricted"
    monkeypatch.setattr(db, "get_catalog_schema", lambda: ("main", "cost"))
    monkeypatch.setattr(db, "execute_query", Mock(side_effect=RuntimeError("offline")))
    monkeypatch.setattr(db, "execute_write", Mock(side_effect=RuntimeError("offline")))
    with pytest.raises(HTTPException) as error:
        await auth.require_setup_admin(installer)
    assert error.value.status_code == 503
    monkeypatch.setattr(db, "read_dbfs_setup_complete", lambda: True)
    with pytest.raises(HTTPException) as error:
        await auth.bootstrap_admin_atomic(installer)
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_consumer_cannot_read_role_directory(monkeypatch):
    monkeypatch.setattr(
        settings, "_load_user_permissions",
        lambda: {"admins": ["owner@example.com"], "consumers": ["viewer@example.com"]},
    )
    with pytest.raises(HTTPException) as error:
        await settings.get_user_permissions(request())
    assert error.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [True, False])
async def test_audit_exact_written_roles_only_after_success(monkeypatch, fail):
    audit = Mock()
    monkeypatch.setattr(server, "access_audit", audit, raising=False)
    owner, actor = "owner@example.com", "viewer@example.com"
    before = {"admins": [owner, actor], "consumers": [], "owner": owner}
    monkeypatch.setattr(settings, "_require_admin", lambda _: actor)
    monkeypatch.setattr(settings, "_load_user_permissions", lambda: before)
    monkeypatch.setattr(settings, "_ensure_permissions_table", lambda: None)

    async def deployment():
        return {"deployer": actor}

    monkeypatch.setattr(health, "deployment_metadata", deployment)
    write = Mock(side_effect=RuntimeError("offline") if fail else None)
    monkeypatch.setattr(db, "execute_write", write)
    data = settings.UserPermissionsModel(
        admins=[actor, owner.upper(), actor.upper()],
        consumers=[owner, " Reader@example.com ", "reader@example.com", ""],
    )
    if fail:
        with pytest.raises(HTTPException):
            await settings.save_user_permissions(request(), data)
        audit.roles_saved.assert_not_called()
        return
    await settings.save_user_permissions(request(), data)
    params = write.call_args.args[1]
    rows = [(params[f"role_{i}"], params[f"email_{i}"]) for i in range(len(params) // 2)]
    assert rows == [("owner", owner), ("admin", actor), ("consumer", "reader@example.com")]
    audit.roles_saved.assert_called_once_with(actor, before, rows, "roles")
