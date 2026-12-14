"""Centralized, fail-closed application authorization."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

from fastapi import HTTPException, Request

logger = logging.getLogger(__name__)

_PERMISSION_READ_TIMEOUT_SECONDS = 8.0
_IDENTITY_VERIFY_TIMEOUT_SECONDS = 8.0
_PROVISIONAL_SETUP_OWNER_FILE = os.path.join(
    os.path.dirname(__file__), "..", ".settings", "provisional_setup_owner.json"
)


class PermissionState(str, Enum):
    """Durable permission-store lifecycle states."""

    UNINITIALIZED = "uninitialized"
    BOOTSTRAPPABLE = "bootstrappable"
    CONFIGURED = "configured"


@dataclass(frozen=True)
class PermissionSnapshot:
    state: PermissionState
    admins: tuple[str, ...]
    consumers: tuple[str, ...]
    loaded_at: float
    owner: str | None = None
    owner_created: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "admins": list(self.admins),
            "consumers": list(self.consumers),
            "owner": self.owner,
        }


class PermissionStoreUnavailable(RuntimeError):
    """The durable permission state could not be proven."""


def identity_is_trusted() -> bool:
    """Only the managed Apps proxy supplies a trusted forwarded identity."""
    return bool(os.getenv("DATABRICKS_APP_NAME", "").strip())


def is_explicit_local_mode() -> bool:
    """Return whether insecure local identity/file fallbacks were explicitly enabled."""

    return not identity_is_trusted() and os.getenv("COST_OBS_ENV", "").strip().lower() == "local"


def _single_proxy_header(headers: Any, name: str) -> str:
    if not identity_is_trusted():
        return ""
    values = headers.getlist(name) if hasattr(headers, "getlist") else [
        value for key, value in headers.items() if key.lower() == name
    ]
    if len(values) != 1:
        return ""
    value = (values[0] or "").strip()
    if "," in value or any(not 33 <= ord(char) <= 126 for char in value):
        return ""
    return value


def trusted_email(headers: Any) -> str:
    email = _single_proxy_header(headers, "x-forwarded-email")
    return email.lower() if re.fullmatch(r"[^@]+@[^@]+", email) else ""


def trusted_request_token(request: Request) -> str:
    if not trusted_email(request.headers):
        return ""
    return _single_proxy_header(request.headers, "x-forwarded-access-token")


def request_identity(request: Request) -> str:
    """Resolve request identity without trusting production environment fallbacks."""

    forwarded = trusted_email(request.headers)
    if forwarded:
        return forwarded
    if is_explicit_local_mode():
        local_user = os.getenv("COST_OBS_LOCAL_USER", "").strip()
        if local_user:
            return local_user.lower()
    raise HTTPException(status_code=401, detail="Trusted Databricks Apps identity required")


def _permissions_table() -> str:
    from server.db import (
        StorageConfigurationError,
        get_catalog_schema,
        validate_app_storage_target,
    )

    catalog, schema = get_catalog_schema()
    try:
        validate_app_storage_target(catalog, schema)
    except StorageConfigurationError as exc:
        raise PermissionStoreUnavailable(
            "Durable permission storage is not configured"
        ) from exc
    return f"`{catalog}`.`{schema}`.`app_user_permissions`"


def _ensure_permissions_table() -> str:
    from server.db import execute_write

    table = _permissions_table()
    execute_write(
        f"CREATE TABLE IF NOT EXISTS {table} "
        "(role STRING NOT NULL, email STRING NOT NULL, updated_at TIMESTAMP) USING DELTA",
        None,
    )
    return table


def _snapshot_from_rows(rows: list[dict[str, Any]]) -> PermissionSnapshot:
    owner_emails = [
        str(row.get("email") or "").strip().lower()
        for row in rows
        if row.get("role") == "owner" and str(row.get("email") or "").strip()
    ]
    admin_emails = [
        str(row.get("email") or "").strip().lower()
        for row in rows
        if row.get("role") == "admin" and str(row.get("email") or "").strip()
    ]
    consumer_emails = [
        str(row.get("email") or "").strip().lower()
        for row in rows
        if row.get("role") == "consumer" and str(row.get("email") or "").strip()
    ]
    admins = tuple(dict.fromkeys([*owner_emails, *admin_emails]))
    consumers = tuple(email for email in dict.fromkeys(consumer_emails) if email not in admins)
    if rows and not admins:
        raise PermissionStoreUnavailable("Nonempty permissions have no administrator")
    state = PermissionState.CONFIGURED if admins else PermissionState.BOOTSTRAPPABLE
    return PermissionSnapshot(
        state=state,
        admins=admins,
        consumers=consumers,
        loaded_at=time.monotonic(),
        owner=owner_emails[0] if owner_emails else None,
    )


def _load_permission_snapshot_from_store() -> PermissionSnapshot:
    from server.db import execute_query

    table = _permissions_table()
    rows = execute_query(
        f"SELECT role, email FROM {table}",
        None,
        no_cache=True,
    )
    return _snapshot_from_rows(rows)


def _local_permission_snapshot() -> PermissionSnapshot | None:
    if not is_explicit_local_mode():
        return None
    local_user = os.getenv("COST_OBS_LOCAL_USER", "").strip().lower()
    if not local_user:
        return None
    return PermissionSnapshot(
        state=PermissionState.CONFIGURED,
        admins=(local_user,),
        consumers=(),
        loaded_at=time.monotonic(),
    )


def _read_provisional_setup_owner() -> str | None:
    """Read the verified owner claim used before app storage exists."""
    try:
        with open(_PROVISIONAL_SETUP_OWNER_FILE) as handle:
            email = str(json.load(handle).get("email") or "").strip().lower()
            return email or None
    except (FileNotFoundError, json.JSONDecodeError, OSError, AttributeError):
        return None


def _claim_provisional_setup_owner(email: str) -> tuple[str, bool]:
    """Atomically claim setup ownership while catalog/schema are unconfigured."""
    normalized = email.strip().lower()
    os.makedirs(os.path.dirname(_PROVISIONAL_SETUP_OWNER_FILE), exist_ok=True)
    payload = json.dumps({"email": normalized}).encode()
    try:
        descriptor = os.open(
            _PROVISIONAL_SETUP_OWNER_FILE,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
    except FileExistsError:
        if _read_provisional_setup_owner() != normalized:
            raise HTTPException(409, "Initial setup has already been claimed by another user")
        return normalized, False
    try:
        os.write(descriptor, payload)
    finally:
        os.close(descriptor)
    from server.access_audit import record

    record("setup_claim", normalized, "saved", storage="provisional")
    return normalized, True


def _clear_provisional_setup_owner(email: str) -> None:
    """Remove the temporary claim after the same user becomes durable owner."""
    if _read_provisional_setup_owner() != email.strip().lower():
        return
    try:
        os.remove(_PROVISIONAL_SETUP_OWNER_FILE)
    except FileNotFoundError:
        pass


def get_permission_snapshot_sync() -> PermissionSnapshot:
    """Never authorize from an earlier request, even during an outage."""

    try:
        return _load_permission_snapshot_from_store()
    except Exception as exc:
        local = _local_permission_snapshot()
        if local is not None:
            logger.warning("Using explicit local-mode administrator identity")
            return local
        logger.warning("Durable permission state unavailable (%s)", type(exc).__name__)
        raise PermissionStoreUnavailable(
            "Durable permission state is temporarily unavailable"
        ) from exc


async def get_permission_snapshot() -> PermissionSnapshot:
    """Read permissions off the event loop with a hard request-boundary timeout."""

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(get_permission_snapshot_sync),
            timeout=_PERMISSION_READ_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise PermissionStoreUnavailable(
            "Durable permission state timed out"
        ) from exc


def require_admin_sync(request: Request) -> str:
    """Synchronous fail-closed check; async routes must call it through ``to_thread``."""

    email = request_identity(request)
    try:
        snapshot = get_permission_snapshot_sync()
    except PermissionStoreUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="Administrator authorization is temporarily unavailable",
        ) from exc
    if snapshot.state is not PermissionState.CONFIGURED:
        raise HTTPException(
            status_code=403,
            detail="An administrator must be bootstrapped before this action",
        )
    if email not in snapshot.admins:
        raise HTTPException(status_code=403, detail="Admin role required")
    return email


async def require_admin(request: Request) -> str:
    """Fail-closed async route dependency that never runs warehouse SQL on the event loop."""

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(require_admin_sync, request),
            timeout=_PERMISSION_READ_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail="Administrator authorization timed out",
        ) from exc


def _installer_email() -> str:
    """Use the pinned installer or original Apps creator, never the last deployer."""
    if is_explicit_local_mode():
        return os.getenv("COST_OBS_LOCAL_USER", "").strip().lower()
    if not identity_is_trusted():
        return ""
    configured = os.getenv("INSTALLER_EMAIL", "").strip().lower()
    if configured:
        return configured
    from server.db import get_workspace_client

    app = get_workspace_client().apps.get(os.environ["DATABRICKS_APP_NAME"].strip())
    return str(app.creator or "").strip().lower()


async def require_installer(request: Request) -> str:
    """Verify the installer identity; this alone never grants app or setup access."""
    email = await resolve_verified_apps_identity(request)
    try:
        installer = await asyncio.wait_for(
            asyncio.to_thread(_installer_email), timeout=_IDENTITY_VERIFY_TIMEOUT_SECONDS
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Cannot verify app installer") from exc
    if not installer or email != installer:
        raise HTTPException(status_code=403, detail="Only the installer can claim initial setup")
    # An empty or missing permissions table is not proof of a new installation.
    # Completion markers can veto bootstrap but can never grant a role.
    from server.db import read_dbfs_setup_complete
    from server.routers.setup import SETUP_DONE_FILE

    if os.path.exists(SETUP_DONE_FILE) or await asyncio.to_thread(read_dbfs_setup_complete):
        raise HTTPException(status_code=409, detail="Initial setup has already completed")
    return email


def _missing_setup_schema(exc: Exception) -> bool:
    return any(code in str(exc) for code in ("SCHEMA_NOT_FOUND", "CATALOG_NOT_FOUND", "NO_SUCH_CATALOG"))


async def require_setup_admin(request: Request) -> str:
    """Authorize setup, including the verified owner before storage is created."""
    try:
        return await require_admin(request)
    except HTTPException as exc:
        if exc.status_code == 403 and exc.detail != (
            "An administrator must be bootstrapped before this action"
        ):
            raise
        if exc.status_code not in (403, 503):
            raise

    if _read_provisional_setup_owner() != request_identity(request):
        raise HTTPException(status_code=403, detail="The verified setup owner must complete initial setup")
    email = await require_installer(request)
    from server.db import get_catalog_schema

    catalog, schema = await asyncio.to_thread(get_catalog_schema)
    if not catalog or not schema:
        return email

    try:
        won, _durable = await asyncio.wait_for(
            asyncio.to_thread(bootstrap_admin_atomic_sync, email),
            timeout=_PERMISSION_READ_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        if _missing_setup_schema(exc):
            return email
        raise HTTPException(status_code=503, detail="Cannot verify durable setup owner") from exc
    if not won:
        raise HTTPException(
            status_code=409,
            detail="An administrator has already been configured",
        )
    _clear_provisional_setup_owner(email)
    return email


async def get_user_role(request: Request) -> str:
    """Return a fail-closed display role for an authenticated app user."""

    email = request_identity(request)
    try:
        snapshot = await get_permission_snapshot()
    except PermissionStoreUnavailable:
        return "restricted"
    if snapshot.state is PermissionState.CONFIGURED and email in snapshot.admins:
        return "admin"
    if snapshot.state is PermissionState.CONFIGURED and email in snapshot.consumers:
        return "consumer"
    return "restricted"


async def resolve_verified_apps_identity(request: Request) -> str:
    """Verify the caller with their forwarded Databricks Apps OAuth token."""

    forwarded_email = request_identity(request)
    token = trusted_request_token(request)
    if is_explicit_local_mode() and not token:
        return request_identity(request)
    if not token:
        raise HTTPException(
            status_code=401,
            detail="A trusted Databricks Apps OAuth identity is required",
        )

    def _verify() -> str:
        from databricks.sdk import WorkspaceClient

        host = os.getenv("DATABRICKS_HOST", "").strip()
        if not host:
            raise RuntimeError("Databricks workspace host is unavailable")
        client = WorkspaceClient(host=host, token=token, auth_type="pat")
        me = client.current_user.me()
        return str(me.user_name or "").strip().lower()

    try:
        verified_email = await asyncio.wait_for(
            asyncio.to_thread(_verify),
            timeout=_IDENTITY_VERIFY_TIMEOUT_SECONDS,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Databricks Apps caller identity verification failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=401,
            detail="Databricks Apps caller identity could not be verified",
        ) from exc
    if forwarded_email != verified_email:
        raise HTTPException(
            status_code=401,
            detail="Forwarded identity does not match the OAuth caller",
        )
    return verified_email


def bootstrap_admin_atomic_sync(email: str) -> tuple[bool, PermissionSnapshot]:
    """Atomically claim the durable singleton owner row for the first caller."""

    from dataclasses import replace

    from server.access_audit import roles_saved
    from server.db import execute_query, execute_write

    normalized = email.strip().lower()
    table = _ensure_permissions_table()
    # MERGE rowcount is not reliable across connectors. Verify this write's
    # timestamp, not just membership, including after an ambiguous commit.
    claim_us = time.time_ns() // 1000

    def read_result():
        rows = execute_query(
            f"SELECT role, email, unix_micros(updated_at) AS claim_us FROM {table}",
            None,
            no_cache=True,
        ) or []
        snapshot = _snapshot_from_rows(rows)
        if snapshot.owner == normalized and any(
            row["role"] == "owner" and row.get("claim_us") == claim_us for row in rows
        ):
            roles_saved(normalized, {}, [("owner", normalized)], "bootstrap_admin")
            snapshot = replace(snapshot, owner_created=True)
        return snapshot

    # Delta's optimistic concurrency control serializes concurrent writers to this
    # table. The merge is unmatched only while the table is empty, making
    # the singleton ``owner`` insert a one-statement compare-and-set.
    try:
        execute_write(
            f"MERGE INTO {table} AS target "
            "USING (SELECT :email AS email) AS source "
            "ON TRUE "
            "WHEN NOT MATCHED THEN INSERT (role, email, updated_at) "
            "VALUES ('owner', source.email, timestamp_micros(CAST(:claim_us AS BIGINT)))",
            {"email": normalized, "claim_us": claim_us},
        )
    except Exception:
        # Concurrent Delta writers may surface an optimistic-transaction conflict.
        # Resolve it by reading the committed winner; only re-raise if no durable
        # administrator exists after the failed compare-and-set.
        conflict_snapshot = read_result()
        if conflict_snapshot.state is not PermissionState.CONFIGURED:
            raise
        return normalized in conflict_snapshot.admins, conflict_snapshot
    snapshot = read_result()
    return normalized in snapshot.admins, snapshot


async def bootstrap_admin_atomic(request: Request) -> tuple[str, bool]:
    """Verify identity and atomically bootstrap exactly one durable administrator."""

    email = await require_installer(request)
    from server.db import get_catalog_schema

    catalog, schema = await asyncio.to_thread(get_catalog_schema)
    if not catalog or not schema:
        return _claim_provisional_setup_owner(email)
    try:
        won, snapshot = await asyncio.wait_for(
            asyncio.to_thread(bootstrap_admin_atomic_sync, email),
            timeout=_PERMISSION_READ_TIMEOUT_SECONDS,
        )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail="Administrator bootstrap timed out",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        if _missing_setup_schema(exc):
            return _claim_provisional_setup_owner(email)
        logger.error("Atomic administrator bootstrap failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Administrator bootstrap storage is unavailable",
        ) from exc
    if not won:
        raise HTTPException(
            status_code=409,
            detail="An administrator has already been configured",
        )
    _clear_provisional_setup_owner(email)
    return email, snapshot.owner_created


_SENSITIVE_DIAGNOSTIC_KEYS = {
    "catalog",
    "schema",
    "host",
    "hostname",
    "http_path",
    "path",
    "client_id",
    "sp_client_id",
    "databricks_client_id",
    "databricks_host",
    "databricks_http_path",
}
_URL_PATTERN = re.compile(r"https?://[^\s\"']+", re.IGNORECASE)
_DBFS_PATH_PATTERN = re.compile(r"(?:dbfs:)?/[A-Za-z0-9_.\-/]+")
_UUID_PATTERN = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_UC_IDENTIFIER_PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")


def validate_uc_table_identifier(value: str) -> str:
    """Validate and normalize a strict three-part Unity Catalog table identifier."""

    normalized = str(value or "").strip()
    parts = normalized.split(".")
    if len(parts) != 3 or any(not _UC_IDENTIFIER_PART.fullmatch(part) for part in parts):
        raise ValueError(
            "Expected a three-part Unity Catalog identifier: catalog.schema.table"
        )
    return normalized


def redact_diagnostic_payload(value: Any) -> Any:
    """Remove deployment identifiers and raw backend errors from diagnostics."""

    if isinstance(value, dict):
        status = str(value.get("status") or "").lower()
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            normalized_key = key.lower()
            if normalized_key in _SENSITIVE_DIAGNOSTIC_KEYS:
                continue
            if normalized_key in {"error", "errors", "raw_error", "exception"}:
                redacted[key] = "Diagnostic failed; inspect server logs."
                continue
            if normalized_key in {"detail", "message"} and status in {
                "fail",
                "error",
                "unavailable",
            }:
                redacted[key] = "Diagnostic failed; inspect server logs."
                continue
            redacted[key] = redact_diagnostic_payload(item)
        return redacted
    if isinstance(value, list):
        return [redact_diagnostic_payload(item) for item in value]
    if isinstance(value, tuple):
        return [redact_diagnostic_payload(item) for item in value]
    if isinstance(value, str):
        if value.strip().lower().startswith(("error:", "exception:", "traceback")):
            return "Diagnostic failed; inspect server logs."
        scrubbed = _URL_PATTERN.sub("[redacted-url]", value)
        scrubbed = _DBFS_PATH_PATTERN.sub("[redacted-path]", scrubbed)
        scrubbed = _UUID_PATTERN.sub("[redacted-id]", scrubbed)
        for env_name in (
            "DATABRICKS_CLIENT_ID",
            "DATABRICKS_HOST",
            "DATABRICKS_HTTP_PATH",
            "COST_OBS_CATALOG",
            "COST_OBS_SCHEMA",
        ):
            sensitive_value = os.getenv(env_name, "").strip()
            if sensitive_value:
                scrubbed = scrubbed.replace(sensitive_value, "[redacted]")
        return scrubbed
    return value

