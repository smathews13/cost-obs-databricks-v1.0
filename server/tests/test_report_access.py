import json
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import auth
from server.report_access import ReportAccessMiddleware


@pytest.fixture
def reports(monkeypatch):
    monkeypatch.setenv("DATABRICKS_APP_NAME", "example")
    monkeypatch.delenv("COST_OBS_MASKING_KEY", raising=False)
    monkeypatch.delenv("DATABRICKS_CLIENT_SECRET", raising=False)
    role = AsyncMock(return_value="restricted")
    monkeypatch.setattr(auth, "get_user_role", role)
    monkeypatch.setattr(auth, "_read_provisional_setup_owner", lambda: None)
    app = FastAPI()
    app.add_middleware(ReportAccessMiddleware)
    data = {"userId": "u123", "statement_text": "select private_data", "cost": 23,
            "users": 4, "reason": "shared_scope_unsupported", "detail": "private_data"}

    @app.get("/api/dbsql/bundle")
    def dashboard():
        return data

    @app.get("/api/setup/status")
    def status():
        return {"status": "setup_required", "task": "private_data"}

    @app.get("/api/setup/readiness")
    def readiness():
        return {"overall": "ready", "warehouse": {"granted": True, "id": "private_data"},
                "core": [{"table": "usage", "granted": True, "sql": "private_data"}]}

    client = TestClient(app)
    client.headers["x-forwarded-email"] = "viewer@example.org"
    return client, role


def test_restricted_and_unverified(reports):
    client, _ = reports
    assert client.get("/api/setup/status").json() == {"status": "setup_required"}
    assert client.get("/api/dbsql/bundle").status_code == 403
    del client.headers["x-forwarded-email"]
    assert client.get("/api/dbsql/bundle").status_code == 401
    assert client.get("/api/dbsql/bundle", headers=[("x-forwarded-email", "a@example.org"),
                                                   ("x-forwarded-email", "b@example.org")]).status_code == 401


def test_report_masking_does_not_modify_shared_data(reports):
    client, role = reports
    role.return_value = "admin"
    original = client.get("/api/dbsql/bundle").json()
    assert original["userId"] == "u123"
    role.return_value = "consumer"
    response = client.get("/api/dbsql/bundle")
    assert response.headers["cache-control"] == "private, no-store"
    assert "private_data" not in response.text
    assert response.json()["userId"] == "[masked identity]"
    assert response.json()["cost"] == 23 and response.json()["users"] == 4
    assert response.json()["reason"] == "shared_scope_unsupported"
    role.return_value = "admin"
    assert client.get("/api/dbsql/bundle").json() == original


def test_consumer_readiness_and_denied_write(reports, caplog):
    client, role = reports
    role.return_value = "consumer"
    response = client.get("/api/setup/readiness")
    assert "private_data" not in response.text
    assert response.json()["core"] == [{"table": "usage", "granted": True}]
    for path in ["setup/readiness?refresh=true", "dbsql/queries-by-user", "user/service-principals",
                 "users-groups/user-detail/1", "settings/user-permissions"]:
        assert client.get("/api/" + path).status_code == 403
    assert client.post("/api/settings/user-permissions").status_code == 403
    events = [json.loads(r.message) for r in caplog.records if r.name == "cost_obs.access_audit"]
    assert events[-1]["outcome"] == "denied"
    assert "viewer@example.org" not in str(events)
