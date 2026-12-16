"""V1 access boundary: the app's shared SQL identity is not a viewer entitlement."""

import json

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

from server import access_audit, auth
from server.privacy import mask_payload

_PUBLIC = {"/api/ping", "/api/health"}
_SETUP_STATUS = "/api/setup/status"
_INSTALLER_ROUTES = {
    "/api/settings/config", "/api/settings/catalog", "/api/settings/cloud-provider",
    "/api/setup/list-catalogs", "/api/setup/list-schemas", "/api/setup/readiness",
    "/api/setup/preflight-catalog", "/api/setup/ensure-catalog", "/api/setup/ensure-schema",
    "/api/setup/grant-catalog-access", "/api/setup/grant-sp-system-access",
    "/api/setup/create-tables", "/api/setup/cancel-table-creation", "/api/setup/complete",
    "/api/setup/workspace-filter", "/api/setup/list-workspaces", "/api/setup/save-workspace-filter",
}
_VIEWER_READS = {
    "/api/deployment", "/api/health/sql-warehouse", "/api/user/feedback-targets",
    "/api/setup/readiness", "/api/settings", "/api/settings/mv-sources",
    "/api/settings/auth-status", "/api/settings/billing-access", "/api/settings/pricing-mode",
    "/api/settings/account-price-multiplier", "/api/users-groups/bundle",
    "/api/users-groups/groups-bundle", "/api/users-groups/user-growth",
}
_REPORT_PREFIXES = (
    "/api/billing/", "/api/aiml/", "/api/apps/", "/api/tagging/", "/api/dbsql/",
    "/api/aws-actual/", "/api/azure-actual/", "/api/gcp-actual/", "/api/sql/warehouse-health",
)
_ADMIN_DETAILS = {"/api/aiml/debug-ml-clusters", "/api/dbsql/queries-by-user"}


def _viewer_read(path: str) -> bool:
    return path in _VIEWER_READS or (path.startswith(_REPORT_PREFIXES) and path not in _ADMIN_DETAILS)


async def _consumer_response(response: Response, path: str) -> Response:
    if response.status_code in {204, 304}:
        return response
    if path == "/api/apps/thumbnail" and (
        response.status_code == 404 or response.headers.get("content-type", "").startswith("image/")
    ):
        return response
    if "application/json" not in response.headers.get("content-type", ""):
        return Response(status_code=502)
    try:
        data = json.loads(b"".join([part async for part in response.body_iterator]))
    except (ValueError, TypeError):
        return Response(status_code=502)
    if path == _SETUP_STATUS:
        # The initial installer needs to know whether to claim setup, not see task details.
        data = {"status": data.get("status")} if isinstance(data, dict) else {}
    elif path == "/api/setup/readiness" and isinstance(data, dict):
        data = {
            "overall": data.get("overall"),
            "warehouse": {"granted": data.get("warehouse", {}).get("granted")},
            **{group: [{"table": item.get("table"), "granted": item.get("granted")}
                       for item in data.get(group, [])] for group in ("core", "enhanced")},
        }
    elif path == "/api/settings/auth-status":
        data = {"identity": "service_principal", "user_token_active": False}
    elif path == "/api/settings/billing-access" and isinstance(data, dict):
        data = {"ok": data.get("ok"), "reason": data.get("reason")}
    else:
        if path == "/api/settings" and isinstance(data, dict):
            data = {key: data[key] for key in ("general", "tab_visibility", "pricing", "thresholds")
                    if key in data}
        if path == "/api/deployment" and isinstance(data, dict):
            data.pop("deployer", None)
        if path == "/api/settings/mv-sources" and isinstance(data, dict):
            data = {"local_label": data.get("local_label"), "sources": [
                {key: source[key] for key in ("label", "cloud", "workspace_ids") if key in source}
                for source in data.get("sources", [])
            ]}
        data = mask_payload(data, mask_identities=True, mask_query_text=True, scrub_unstructured=True)
    headers = dict(response.headers)
    headers.pop("content-length", None)
    return JSONResponse(data, status_code=response.status_code, headers=headers, background=response.background)


class ReportAccessMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path.rstrip("/")
        read = request.method == "GET"
        if not path.startswith("/api/") or (read and path in _PUBLIC):
            return await call_next(request)
        email = ""
        try:
            email = auth.request_identity(request)
            # These handlers perform their own role lookup or installer verification.
            if (read and path == "/api/user/me") or (
                request.method == "POST" and path == "/api/setup/bootstrap-admin"
            ):
                response = await call_next(request)
            else:
                role = await auth.get_user_role(request)
                request.state.cost_obs_role = role
                if role != "admin":
                    if read and path == _SETUP_STATUS:
                        if role == "restricted" and auth._read_provisional_setup_owner() == email:
                            await auth.require_setup_admin(request)
                            role = "installer"
                    elif role == "restricted" and path in _INSTALLER_ROUTES:
                        await auth.require_setup_admin(request)
                        role = "installer"
                    elif not (role == "consumer" and read and _viewer_read(path)):
                        raise HTTPException(403, "Access to this resource has not been granted.")
                    elif path in {"/api/setup/readiness", "/api/settings/mv-sources"} and request.query_params:
                        raise HTTPException(403, "Detailed checks require an administrator.")
                request.state.cost_obs_role = role
                response = await call_next(request)
                if role not in {"admin", "installer"}:
                    response = await _consumer_response(response, path)
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        response.headers["Cache-Control"] = "private, no-store"
        action = access_audit.POST_ACTIONS.get(path)
        status = response.status_code
        if request.method == "POST" and action and status >= 400:
            outcome = "denied" if status in {401, 403} else "failed" if status >= 500 else "rejected"
            access_audit.record(action, email, outcome, http_status=status)
        return response
