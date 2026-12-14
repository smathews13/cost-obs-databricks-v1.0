"""Setup API endpoints for initializing materialized views."""

import asyncio
import json
import logging
import os
import re as _re
import threading
import time
import uuid
from concurrent.futures import Future as _Future
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request

from server.db import _user_token as _db_user_token
from server.db import get_workspace_client
from server.materialized_views import (
    _MV_TABLES,
    check_materialized_views_exist,
    create_materialized_views,
    drop_materialized_views,
    get_catalog_schema,
    refresh_materialized_views,
)

router = APIRouter()
logger = logging.getLogger(__name__)


async def _require_setup_admin(request: Request) -> str:
    """Use the setup-aware policy while initial storage is being created."""
    from server.auth import require_setup_admin

    return await require_setup_admin(request)


SETTINGS_DIR = os.path.join(os.path.dirname(__file__), "..", "..", ".settings")
# Written when the setup wizard completes. This file lives in .settings/ which is
# wiped on every Databricks Apps git redeploy — ensuring the wizard always runs on
# a fresh deployment, even if tables already exist from a previous run.
SETUP_DONE_FILE = os.path.join(SETTINGS_DIR, "setup_done.json")

# In-process state mirrored to disk for cross-worker status and cancellation.
_create_task_state: dict = {
    "status": "idle",
    "error": None,
    "started_at": None,
    "started_at_epoch": None,
    "elapsed_seconds": None,
    "table_progress": {},
    "table_errors": {},
    "phase": "idle",
    "run_id": None,
    "revision": 0,
    "cancel_requested_at": None,
}  # idle | running | cancelling | cancelled | interrupted | done | error

_TASK_STATE_FILE = os.path.join(SETTINGS_DIR, "build_progress.json")
_TASK_CANCEL_DIR = os.path.join(SETTINGS_DIR, "build_cancellations")


def _cancel_marker(run_id: str) -> str:
    return os.path.join(_TASK_CANCEL_DIR, run_id)


def _is_cancel_requested(run_id: str) -> bool:
    return bool(run_id) and os.path.exists(_cancel_marker(run_id))


def _request_task_cancel(run_id: str) -> None:
    os.makedirs(_TASK_CANCEL_DIR, exist_ok=True)
    with open(_cancel_marker(run_id), "a"):
        pass


def _clear_task_cancel(run_id: str) -> None:
    try:
        os.remove(_cancel_marker(run_id))
    except FileNotFoundError:
        pass


def _persist_task_state() -> None:
    """Best-effort write of current task state to disk and DBFS for pod-restart recovery."""
    _create_task_state["revision"] = time.time_ns()
    payload = {k: v for k, v in _create_task_state.items() if k != "started_at"}
    payload["saved_at"] = __import__("datetime").datetime.utcnow().isoformat()
    try:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        temporary = f"{_TASK_STATE_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(temporary, "w") as fh:
            json.dump(payload, fh)
        os.replace(temporary, _TASK_STATE_FILE)
    except Exception as exc:
        logger.debug("Could not persist task state to file: %s", exc)
    try:
        from server.db import write_dbfs_build_state

        write_dbfs_build_state(payload)
    except Exception as exc:
        logger.warning("Could not persist task state to DBFS: %s", exc)


def _restore_task_state() -> None:
    """On startup restore last-known task state. 'running' → 'interrupted'; 'done'/'idle' → 'idle'.

    Priority: local .settings/build_progress.json (fast) → DBFS fallback (survives pod restart).
    """
    saved: dict | None = None
    try:
        with open(_TASK_STATE_FILE) as fh:
            saved = json.load(fh)
    except FileNotFoundError:
        # The deterministic release suite must not perform credential discovery
        # or a DBFS request while pytest is still collecting modules. Network
        # blocking fixtures and per-test deadlines are not active at that point.
        if os.getenv("COST_OBS_RELEASE_TESTING") == "1":
            return
        try:
            from server.db import read_dbfs_build_state

            saved = read_dbfs_build_state()
            if saved:
                logger.info("Restored build task state from DBFS (pod restart recovery)")
        except Exception as exc:
            logger.debug("Could not read DBFS build state: %s", exc)
    except Exception as exc:
        logger.debug("Could not restore task state from file: %s", exc)

    if not saved:
        return

    status = saved.get("status", "idle")
    if status in ("running", "cancelling"):
        _create_task_state.update(
            {
                "status": "interrupted",
                "error": None,
                "started_at": None,
                "started_at_epoch": None,
                "elapsed_seconds": None,
                "table_progress": saved.get("table_progress", {}),
                "table_errors": saved.get("table_errors", {}),
                "phase": "interrupted",
                "run_id": saved.get("run_id"),
                "revision": saved.get("revision", 0),
                "cancel_requested_at": saved.get("cancel_requested_at"),
            }
        )
        logger.info("Restored interrupted task state from previous pod session")
    elif status == "error":
        _create_task_state.update(
            {
                "status": "error",
                "error": saved.get("error"),
                "started_at": None,
                "started_at_epoch": None,
                "elapsed_seconds": None,
                "table_progress": saved.get("table_progress", {}),
                "table_errors": saved.get("table_errors", {}),
                "phase": saved.get("phase", "error"),
                "run_id": saved.get("run_id"),
                "revision": saved.get("revision", 0),
                "cancel_requested_at": saved.get("cancel_requested_at"),
            }
        )


_restore_task_state()


def _load_shared_task_state() -> dict | None:
    """Read the build progress the *builder worker* last wrote to the pod filesystem.

    Returns None when the file is absent or unreadable. Kept separate from
    _restore_task_state (which runs once at startup and downgrades 'running' →
    'interrupted'); this reads the live file on every /status poll.
    """
    try:
        with open(_TASK_STATE_FILE) as fh:
            return json.load(fh)
    except Exception:
        return None


# Ordering of task lifecycle states, most-advanced last. Terminal states
# (error, done) outrank the in-flight ones so a finished build is never masked
# by a worker that still thinks it is idle/running.
_TASK_STATE_RANK = {
    "idle": 0,
    "interrupted": 1,
    "running": 2,
    "cancelling": 3,
    "error": 4,
    "done": 5,
    "cancelled": 5,
}


def _reconcile_task_state_from_disk() -> None:
    """Fold the shared on-disk build progress into this worker's in-memory copy.

    Table creation runs in exactly ONE uvicorn worker, but /status is polled
    round-robin across ALL workers (`--workers 2`). A worker that did not run the
    build otherwise reports a stale 'idle' with empty table_progress — which makes
    the setup wizard's progress list flicker between the real list and nothing, and
    never observe the terminal 'done' (so it hangs until the client safety timeout).

    build_progress.json is written by the builder on every table completion and on
    every status transition, so it is the authority whenever it is further along
    than this worker's memory. We only ever move *forward* (higher rank, or same
    rank with more tables done), so the builder worker — which is always at least
    as current — is never regressed by a lagging disk read.
    """
    disk = _load_shared_task_state()
    if not disk:
        return

    def _done_count(state: dict) -> int:
        return sum(1 for v in (state.get("table_progress") or {}).values() if v == "done")

    mem_rank = _TASK_STATE_RANK.get(_create_task_state.get("status", "idle"), 0)
    disk_rank = _TASK_STATE_RANK.get(disk.get("status", "idle"), 0)
    disk_is_newer = int(disk.get("revision") or 0) > int(_create_task_state.get("revision") or 0)
    # A fresh build started after a previous one finished: disk shows 'running'
    # while this (non-builder) worker still holds a stale terminal state. The latest
    # persisted state is only ever 'running' when a build is actually in flight
    # (the builder persists 'done'/'error' when it ends), so adopt it — otherwise
    # this worker would report the old build's 'done' for the new run.
    fresh_rerun = disk.get("status") == "running" and _create_task_state.get("status") in (
        "done",
        "error",
        "cancelled",
    )
    if (
        fresh_rerun
        or disk_is_newer
        or disk_rank > mem_rank
        or (disk_rank == mem_rank and _done_count(disk) > _done_count(_create_task_state))
    ):
        _create_task_state["status"] = disk.get("status", _create_task_state["status"])
        _create_task_state["error"] = disk.get("error")
        _create_task_state["table_progress"] = disk.get("table_progress") or {}
        _create_task_state["table_errors"] = disk.get("table_errors") or {}
        _create_task_state["phase"] = disk.get("phase") or _create_task_state.get("phase")
        _create_task_state["run_id"] = disk.get("run_id")
        _create_task_state["revision"] = disk.get("revision", 0)
        _create_task_state["started_at_epoch"] = disk.get("started_at_epoch")
        _create_task_state["cancel_requested_at"] = disk.get("cancel_requested_at")


# Core billing tables — must exist for the dashboard to be functional.
# Used by get_setup_status to gate the "ready" state.
_CORE_REQUIRED_TABLES = frozenset(
    {
        "daily_usage_summary",
        "daily_product_breakdown",
        "daily_workspace_breakdown",
    }
)


def autodiscover_storage_location() -> tuple[str, str] | None:
    """Use the central safe storage resolver and restore the local setup flag.

    ``server.db.get_catalog_schema`` owns discovery because every startup/API path
    must apply the same owner, managed-catalog, marker-table, and ambiguity gates.
    Keeping a second information-schema-only implementation here previously made it
    possible for startup to adopt a shared or unrelated schema.
    """
    global _setup_confirmed_ready
    from server.db import get_catalog_schema

    cat, sch = get_catalog_schema()
    if not cat or not sch:
        return None

    # The tables exist, so setup was completed — restore the flag too (DBFS-free).
    try:
        import time as _time

        os.makedirs(SETTINGS_DIR, exist_ok=True)
        with open(SETUP_DONE_FILE, "w") as f:
            json.dump({"completed_at": _time.time(), "autodiscovered": True}, f)
        _setup_confirmed_ready = True
    except Exception as e:
        logger.debug("Storage auto-discovery: could not write setup-done flag: %s", e)

    logger.info("Storage auto-discovered and adopted: %s.%s", cat, sch)
    return cat, sch


# Auto-fail bootstrap after this many seconds to prevent infinite spinner
_BOOTSTRAP_TIMEOUT_SECONDS = 25 * 60  # 25 minutes

# Once confirmed True in this process, skip all DBFS/UC checks on subsequent requests.
# Saves ~500ms per status call for every user after the first successful check.
# Reset to False only on explicit cache-bust (never happens at runtime).
_setup_confirmed_ready: bool = False


SYSTEM_TABLE_GRANTS = [
    ("USE CATALOG", "CATALOG", "system"),
    ("USE SCHEMA", "SCHEMA", "system.billing"),
    ("SELECT", "TABLE", "system.billing.usage"),
    ("SELECT", "TABLE", "system.billing.list_prices"),
    ("SELECT", "TABLE", "system.billing.account_prices"),
    ("USE SCHEMA", "SCHEMA", "system.query"),
    ("SELECT", "TABLE", "system.query.history"),
    ("USE SCHEMA", "SCHEMA", "system.compute"),
    ("SELECT", "TABLE", "system.compute.clusters"),
    ("SELECT", "TABLE", "system.compute.warehouses"),
    ("SELECT", "TABLE", "system.compute.warehouse_events"),
    ("USE SCHEMA", "SCHEMA", "system.lakeflow"),
    ("SELECT", "TABLE", "system.lakeflow.jobs"),
    ("SELECT", "TABLE", "system.lakeflow.pipelines"),
    ("SELECT", "TABLE", "system.lakeflow.job_run_timeline"),
    ("USE SCHEMA", "SCHEMA", "system.serving"),
    ("SELECT", "TABLE", "system.serving.served_entities"),
    ("USE SCHEMA", "SCHEMA", "system.access"),
    ("SELECT", "TABLE", "system.access.audit"),
    ("SELECT", "TABLE", "system.access.workspaces_latest"),
]


def _restore_setup_completion_markers() -> None:
    """Best-effort marker repair after durable core tables prove setup completed."""
    try:
        import time as _time

        os.makedirs(SETTINGS_DIR, exist_ok=True)
        with open(SETUP_DONE_FILE, "w") as marker:
            json.dump(
                {"completed_at": _time.time(), "restored_from_tables": True},
                marker,
            )
    except OSError as error:
        logger.warning("Could not restore local setup completion marker: %s", error)
    try:
        from server.db import write_dbfs_setup_complete

        write_dbfs_setup_complete()
    except Exception as error:
        logger.debug("Could not restore DBFS setup completion marker: %s", error)


@router.get("/status")
async def get_setup_status() -> dict[str, Any]:
    """Check setup status for the wizard gate.

    setup_done.json lives in .settings/ which is wiped on every Databricks Apps
    git redeploy. If the file is absent the wizard always shows, regardless of
    whether tables already exist from a previous deployment.

    The only exception: if a table-creation task is actively running (the wizard
    is on the create-tables step and polling), return 'initializing' so it keeps
    polling instead of resetting back to the wizard start.
    """
    global _setup_confirmed_ready
    import asyncio as _asyncio

    # Cross-worker reconciliation: adopt the shared build progress written by
    # whichever worker is running the build. Without this, polls that land on a
    # non-builder worker make the wizard's progress list flicker and never see
    # the terminal 'done'. Cheap (one small local file read); safe (forward-only).
    _reconcile_task_state_from_disk()

    # In-memory fast-path: once we've confirmed ready in this process, skip all I/O.
    # Cuts response time from ~500ms (DBFS + UC round-trips) to <1ms for every user
    # after the first successful check. Prevents Safari/cold-start wizard flashes.
    if _setup_confirmed_ready and _create_task_state["status"] not in (
        "running",
        "cancelling",
    ):
        catalog, schema = get_catalog_schema()
        return {
            "catalog": catalog,
            "schema": schema,
            "tables": {},
            "all_tables_exist": True,
            "missing_tables": [],
            "status": "ready",
            "task": _create_task_state.copy(),
            "next_poll_ms": 30000,
        }

    # While table creation is active (wizard polling mid-flow), keep returning
    # initializing regardless of setup_done state so the wizard doesn't reset.
    if _create_task_state["status"] in ("running", "cancelling"):
        import time as _time

        catalog, schema = get_catalog_schema()
        started_epoch = _create_task_state.get("started_at_epoch")
        if started_epoch:
            elapsed = max(0, int(_time.time() - started_epoch))
        else:
            started = _create_task_state.get("started_at") or _time.monotonic()
            elapsed = int(_time.monotonic() - started)
        _create_task_state["elapsed_seconds"] = elapsed
        cancel_requested_at = _create_task_state.get("cancel_requested_at")
        if (
            _create_task_state["status"] == "cancelling"
            and cancel_requested_at
            and _time.time() - cancel_requested_at > 90
            and _create_task_state.get("phase") != "cancellation_stalled"
        ):
            _create_task_state["phase"] = "cancellation_stalled"
            _create_task_state["error"] = (
                "Cancellation did not finish within 90 seconds. "
                "The original build remains blocked from retrying to prevent overlapping writes. "
                "Restart the app if it does not finish."
            )
            _persist_task_state()
        if _create_task_state["status"] == "running" and elapsed > _BOOTSTRAP_TIMEOUT_SECONDS:
            run_id = str(_create_task_state.get("run_id") or "")
            if run_id:
                _request_task_cancel(run_id)
                from server.db import cancel_sql_operation

                cancel_sql_operation(run_id)
            _create_task_state["status"] = "cancelling"
            _create_task_state["error"] = (
                f"Table creation timed out after {elapsed // 60} minutes. "
                "Cancellation was requested; retry remains blocked until the original build exits."
            )
            _create_task_state["phase"] = "cancellation_stalled"
            _create_task_state["cancel_requested_at"] = _time.time()
            _persist_task_state()
            logger.error("Bootstrap timed out after %ss — requesting cancellation", elapsed)
        return {
            "catalog": catalog,
            "schema": schema,
            "tables": {},
            "all_tables_exist": False,
            "missing_tables": [],
            "status": "initializing",
            "task": _create_task_state.copy(),
            "next_poll_ms": 5000,
        }

    catalog, schema = get_catalog_schema()

    # No catalog configured — wizard must run first.
    if not catalog or not schema:
        return {
            "catalog": catalog,
            "schema": schema,
            "tables": {},
            "all_tables_exist": False,
            "missing_tables": [],
            "status": "setup_required",
            "task": _create_task_state.copy(),
            "next_poll_ms": 30000,
        }

    # Short-circuit: if the local flag is absent (e.g. container restart wiped
    # .settings/) but DBFS records a previous completion, check UC metadata to
    # verify core tables still exist. check_materialized_views_exist uses the UC
    # REST API (no SQL warehouse needed) so this is fast even on a cold start.
    if not os.path.exists(SETUP_DONE_FILE):
        from server.db import read_dbfs_setup_complete

        loop = _asyncio.get_running_loop()
        dbfs_complete = await loop.run_in_executor(None, read_dbfs_setup_complete)
        if dbfs_complete:
            # Verify tables still exist — they may have been dropped between deploys.
            tables = await loop.run_in_executor(
                None, check_materialized_views_exist, catalog, schema
            )
            core_exist = all(tables.get(t, False) for t in _CORE_REQUIRED_TABLES)
            if not core_exist:
                # DBFS flag is stale — tables are gone. Wizard must run again.
                missing = [name for name, exists in tables.items() if not exists]
                logger.info(
                    "DBFS flag set but core tables missing (%s) — returning setup_required", missing
                )
                return {
                    "catalog": catalog,
                    "schema": schema,
                    "tables": tables,
                    "all_tables_exist": False,
                    "missing_tables": missing,
                    "status": "setup_required",
                    "task": _create_task_state.copy(),
                    "next_poll_ms": 30000,
                }
            # Tables exist — restore setup_done.json for future fast-paths.
            try:
                import datetime as _dt

                os.makedirs(SETTINGS_DIR, exist_ok=True)
                with open(SETUP_DONE_FILE, "w") as _f:
                    json.dump(
                        {
                            "completed_at": _dt.datetime.utcnow().isoformat(),
                            "restored_from_dbfs": True,
                        },
                        _f,
                    )
                logger.info("setup_done.json restored from DBFS flag (container restart)")
            except Exception as _e:
                logger.warning(f"Could not restore setup_done.json: {_e}")
            _setup_confirmed_ready = True
            return {
                "catalog": catalog,
                "schema": schema,
                "tables": tables,
                "all_tables_exist": True,
                "missing_tables": [],
                "status": "ready",
                "task": _create_task_state.copy(),
                "next_poll_ms": 30000,
            }

    loop = _asyncio.get_running_loop()
    tables = await loop.run_in_executor(None, check_materialized_views_exist, catalog, schema)

    # Compute table state before the setup_done.json check so auto-heal can
    # use core_exist as a signal that setup was genuinely completed before.
    core_exist = all(tables.get(t, False) for t in _CORE_REQUIRED_TABLES)
    all_exist = all(tables.values())
    missing = [name for name, exists in tables.items() if not exists]

    if not os.path.exists(SETUP_DONE_FILE):
        # Git redeploys wipe the local marker. Existing core tables in this app's
        # configured catalog/schema are durable evidence that setup already ran,
        # so recover instead of forcing the wizard over a healthy deployment.
        # Do not treat a stopped or failed in-progress build as completion: the
        # three core tables can exist after Stop and reset, and writing the
        # marker would hide the wizard before the user finished.
        incomplete_build = _create_task_state.get("status") in (
            "cancelled",
            "interrupted",
            "error",
        )
        if core_exist and not incomplete_build:
            await loop.run_in_executor(None, _restore_setup_completion_markers)
            _setup_confirmed_ready = True
            return {
                "catalog": catalog,
                "schema": schema,
                "tables": tables,
                "all_tables_exist": all_exist,
                "missing_tables": missing,
                "status": "ready",
                "recovered_from_tables": True,
                "task": _create_task_state.copy(),
                "next_poll_ms": 30000,
            }
        return {
            "catalog": catalog,
            "schema": schema,
            "tables": tables,
            "all_tables_exist": core_exist,
            "missing_tables": missing,
            "status": "setup_required",
            "task": _create_task_state.copy(),
            "next_poll_ms": 30000,
        }

    if not core_exist:
        # setup_done.json exists but core tables aren't built yet — background build
        # in progress or tables were dropped after a completed setup. Return "ready"
        # so the dashboard shows (falls back to direct system-table queries). Don't
        # force the wizard again: the user already completed setup.
        _setup_confirmed_ready = True
        return {
            "catalog": catalog,
            "schema": schema,
            "tables": tables,
            "all_tables_exist": False,
            "missing_tables": missing,
            "status": "ready",
            "tables_building": True,
            "task": _create_task_state.copy(),
            "next_poll_ms": 5000,
        }

    # Core tables exist (checked above) and setup_done.json is present (either
    # pre-existing or just auto-healed). Non-core tables being absent just means
    # some SQL/job views are still building — the dashboard falls back gracefully.
    # Never return "setup_required" here: it would re-show the wizard incorrectly.
    _setup_confirmed_ready = True
    return {
        "catalog": catalog,
        "schema": schema,
        "tables": tables,
        "all_tables_exist": all_exist,
        "missing_tables": missing,
        "status": "ready",
        "task": _create_task_state.copy(),
        "next_poll_ms": 30000,
    }


@router.post("/complete")
async def mark_setup_complete(
    request: Request, background_tasks: BackgroundTasks
) -> dict[str, Any]:
    """Write setup_done.json and kick off the initial MV build in the background.

    Called by the frontend when the user clicks 'Complete' in the setup wizard.
    Without this file, every fresh git redeploy will show the wizard.
    The background rebuild creates all materialized views so the dashboard has
    data immediately after setup — no manual Rebuild click required.
    """
    await _require_setup_admin(request)
    global _setup_confirmed_ready
    try:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        with open(SETUP_DONE_FILE, "w") as f:
            import time as _time

            json.dump({"completed_at": _time.time()}, f)
        logger.info("Setup wizard marked complete — setup_done.json written")
    except Exception as e:
        logger.error(f"Failed to write setup_done.json: {e}")
        return {"ok": False, "error": str(e)}

    _setup_confirmed_ready = True

    # Persist to DBFS so the flag survives container restarts (Databricks Apps
    # recreates the container from scratch on every stop/start, wiping .settings/).
    from server.db import write_dbfs_setup_complete

    write_dbfs_setup_complete()

    # Invalidate the settings/tables cache so the post-setup check shows fresh data.
    from server.routers import settings as _settings_router

    _settings_router._tables_cache = None

    # Reset the billing MV availability cache so the first post-setup request
    # re-detects the newly created tables instead of serving a stale "unavailable"
    # result for up to 30 minutes.
    try:
        from server.routers.billing import _mv_cache

        _mv_cache["available"] = None
        _mv_cache["checked_at"] = 0
    except Exception:
        pass

    # Kick off the initial MV build in the background — the catalog/schema were
    # just created so no data exists yet.  Failures are non-fatal: the dashboard
    # falls back to direct system-table queries until the build completes.
    try:
        catalog, schema = get_catalog_schema()
        if catalog and schema:
            background_tasks.add_task(_refresh_tables_task, catalog, schema)
            logger.info(f"Initial MV build queued for {catalog}.{schema}")
    except Exception as e:
        logger.warning(f"Could not queue initial MV build (non-fatal): {e}")

    return {"ok": True}


@router.post("/mark-complete")
async def mark_setup_complete_manual(request: Request) -> dict[str, Any]:
    """Mark setup complete WITHOUT triggering a rebuild.

    For when the app-managed tables already exist but the app lost its
    completion flag (e.g. a redeploy wiped .settings/ and DBFS is disabled, so
    the durable flag couldn't be restored). Lets the user dismiss the
    'setup incomplete' banner directly instead of re-running the wizard.
    """
    await _require_setup_admin(request)
    global _setup_confirmed_ready
    try:
        import time as _time

        os.makedirs(SETTINGS_DIR, exist_ok=True)
        with open(SETUP_DONE_FILE, "w") as f:
            json.dump({"completed_at": _time.time(), "manual": True}, f)
    except Exception as e:
        logger.error(f"Failed to write setup_done.json (manual mark-complete): {e}")
        return {"ok": False, "error": str(e)}

    _setup_confirmed_ready = True
    # Best-effort durable copy (no-op where DBFS is disabled).
    try:
        from server.db import write_dbfs_setup_complete

        write_dbfs_setup_complete()
    except Exception as e:
        logger.debug("mark-complete: DBFS persist skipped (non-fatal): %s", e)
    # Invalidate the settings tables cache so status reflects complete immediately.
    try:
        from server.routers import settings as _settings_router

        _settings_router._tables_cache = None
    except Exception:
        pass
    return {"ok": True}


@router.post("/rerun")
async def rerun_setup(request: Request) -> dict[str, Any]:
    """Clear setup_done.json and reset task state so the wizard shows again.

    Called when an admin clicks Re-run Setup Wizard in Settings. Safe to call
    at any time — existing tables are left in place and are not dropped.
    """
    await _require_setup_admin(request)
    _reconcile_task_state_from_disk()
    if _create_task_state.get("status") in ("running", "cancelling"):
        raise HTTPException(
            status_code=409,
            detail="Stop the active table build before re-running setup.",
        )
    try:
        if os.path.exists(SETUP_DONE_FILE):
            os.remove(SETUP_DONE_FILE)
            logger.info("setup_done.json removed — wizard will reappear on next load")
    except Exception as e:
        logger.warning(f"Could not remove setup_done.json: {e}")

    _create_task_state["status"] = "idle"
    _create_task_state["error"] = None
    _create_task_state["started_at"] = None
    _create_task_state["started_at_epoch"] = None
    _create_task_state["elapsed_seconds"] = None
    _create_task_state["table_progress"] = {}
    _create_task_state["table_errors"] = {}
    _create_task_state["phase"] = "idle"
    _create_task_state["run_id"] = None
    _create_task_state["cancel_requested_at"] = None
    _persist_task_state()

    return {"ok": True}


@router.post("/reset-bootstrap")
async def reset_bootstrap_state(request: Request) -> dict[str, Any]:
    """Reset the in-process bootstrap state so auto-init can retry.

    Call this if the app is stuck on the 'Setting up your workspace' spinner.
    Resets the internal task state to 'idle' so the next /status poll will
    attempt auto-bootstrap again (or fall through to setup_required if no
    user token is available).
    """
    await _require_setup_admin(request)
    _reconcile_task_state_from_disk()
    if _create_task_state.get("status") in ("running", "cancelling"):
        raise HTTPException(
            status_code=409,
            detail="Stop the active table build before resetting setup state.",
        )
    prev = _create_task_state.copy()
    _create_task_state.update(
        {
            "status": "idle",
            "error": None,
            "started_at": None,
            "started_at_epoch": None,
            "elapsed_seconds": None,
            "table_progress": {},
            "table_errors": {},
            "phase": "idle",
            "run_id": None,
            "cancel_requested_at": None,
        }
    )
    _persist_task_state()
    logger.info(f"Bootstrap state manually reset (was: {prev})")
    return {"ok": True, "previous": prev, "current": _create_task_state.copy()}


@router.get("/bootstrap-state")
async def get_bootstrap_state(request: Request) -> dict[str, Any]:
    """Return current in-process bootstrap task state for debugging."""
    await _require_setup_admin(request)
    return _create_task_state.copy()


def _grant_identifier(part: str) -> str:
    return "`" + part.replace("`", "``") + "`"


def _build_system_grants_sql(sp_id: str) -> str:
    if not sp_id:
        return ""
    return "\n".join(
        f"GRANT {privilege} ON {kind} "
        f"{'.'.join(map(_grant_identifier, name.split('.')))} TO {_grant_identifier(sp_id)};"
        for privilege, kind, name in SYSTEM_TABLE_GRANTS
    )


def _manual_access(catalog: str, schema: str = "", *, system: bool = False) -> dict[str, Any]:
    """Return instructions only. App administrators are not necessarily UC grantors."""
    sp_id = os.getenv("DATABRICKS_CLIENT_ID", "").strip()
    statements = []
    message = "No permissions changed. "
    if not sp_id:
        message += "Configure the app service principal (DATABRICKS_CLIENT_ID), then retry."
    else:
        sp, cat, sch = map(_grant_identifier, (sp_id, catalog, schema))
        if catalog:
            message += (
                "Ask the catalog and schema owners or authorized grantors to create any missing "
                "storage and run the applicable storage SQL. "
            )
            statements.append(f"GRANT USE CATALOG ON CATALOG {cat} TO {sp};")
            if schema:
                statements.extend(
                    f"GRANT {privilege} ON SCHEMA {cat}.{sch} TO {sp};"
                    for privilege in ("USE SCHEMA", "CREATE TABLE")
                )
        if system:
            message += (
                "Ask a metastore admin or authorized system table grantor to run only the "
                "statements needed for enabled features, then retry."
            )
            statements.append(_build_system_grants_sql(sp_id))
    sql = "\n".join(statements)
    return {
        "ok": False,
        "status": "manual_required",
        "message": message.strip(),
        "sp_client_id": sp_id,
        "applied": 0,
        "failed": 0,
        "errors": [message.strip()],
        "needs_admin": True,
        "obo_scope_missing": False,
        "grants_sql": sql,
        "sql": sql,
    }


@router.post("/grant-sp-system-access")
async def grant_sp_system_access(request: Request) -> dict[str, Any]:
    await _require_setup_admin(request)
    catalog, schema = get_catalog_schema()
    return {"catalog": catalog, "schema": schema, **_manual_access(catalog, schema, system=True)}


def _clean_sdk_error(msg: str) -> str:
    """Strip Databricks SDK config debug blob from exception messages.

    SDK exceptions append '. Config: host=..., client_id=...' to every error.
    That leaks credentials and is not useful to display in the UI.
    """
    for marker in (". Config:", " Config: ", "\nConfig:"):
        idx = msg.find(marker)
        if idx > 0:
            return msg[:idx]
    return msg


def _execute_as_sp(sql: str) -> list[dict]:
    """Execute a query as the SP — explicitly clears the user token from context."""
    from server.db import _user_token, execute_query

    tok = _user_token.set("")
    try:
        return execute_query(sql, no_cache=True) or []
    finally:
        _user_token.reset(tok)


def _preflight_catalog_check(catalog: str) -> dict:
    """Verify the target catalog exists using the UC SDK (no warehouse needed).

    Returns {"ok": bool, "status": str, "message": str}.
    Statuses: invalid_config | catalog_missing | catalog_check_failed | ready
    """
    if not catalog:
        return {
            "ok": False,
            "status": "invalid_config",
            "message": "No catalog configured — return to the Storage step.",
        }
    try:
        w = get_workspace_client()
        w.catalogs.get(catalog)
        return {"ok": True, "status": "ready", "message": f"Catalog `{catalog}` is accessible."}
    except Exception as e:
        msg = _clean_sdk_error(str(e))
        if any(
            kw in msg.lower() for kw in ("not found", "does not exist", "404", "catalog_not_found")
        ):
            return {
                "ok": False,
                "status": "catalog_missing",
                "message": (
                    f"Catalog `{catalog}` does not exist. "
                    "Create it in Unity Catalog before continuing."
                ),
            }
        return {
            "ok": False,
            "status": "catalog_check_failed",
            "message": f"Could not verify catalog `{catalog}`: {msg}",
        }


def _verify_built_objects_as_sp(catalog: str, schema: str) -> dict:
    """Probe every MV table with a one-row read as the SP to confirm UC grants propagated.

    Returns {"ok": bool, "failed": list[str], "errors": dict[str, str]}
    """
    failed: list[str] = []
    errors: dict[str, str] = {}
    # Include the two persistence tables required for incremental refreshes and
    # durable rebuild history, not just the dashboard-facing MVs.
    for table in _MV_TABLES + ["app_mv_refresh_state", "app_refresh_log"]:
        try:
            _execute_as_sp(f"SELECT 1 FROM `{catalog}`.`{schema}`.`{table}` LIMIT 1")
        except Exception as e:
            failed.append(table)
            errors[table] = _clean_sdk_error(str(e))
    return {"ok": len(failed) == 0, "failed": failed, "errors": errors}


@router.post("/create-tables")
async def create_tables(
    request: Request,
    background_tasks: BackgroundTasks,
    catalog: str = Query(default=None, description="Target catalog"),
    schema: str = Query(default=None, description="Target schema"),
    run_in_background: bool = Query(default=True, description="Run in background"),
) -> dict[str, Any]:
    """Create all materialized view tables.

    This will create pre-aggregated tables from system tables for fast queries.
    Tables are created with 180 days (6 months) of historical data.

    WARNING: This operation can take several minutes on large accounts.
    Set run_in_background=true (default) to run asynchronously.
    """
    await _require_setup_admin(request)
    _reconcile_task_state_from_disk()
    cat, sch = get_catalog_schema()
    target_catalog = catalog or cat
    target_schema = schema or sch

    if _create_task_state.get("status") in ("running", "cancelling"):
        raise HTTPException(status_code=409, detail="Table creation already in progress")

    if run_in_background:
        import time as _time

        run_id = uuid.uuid4().hex
        _clear_task_cancel(run_id)
        _create_task_state["status"] = "running"
        _create_task_state["error"] = None
        _create_task_state["started_at"] = _time.monotonic()
        _create_task_state["started_at_epoch"] = _time.time()
        _create_task_state["elapsed_seconds"] = 0
        _create_task_state["phase"] = "creating_tables"
        _create_task_state["run_id"] = run_id
        _create_task_state["table_errors"] = {}
        _create_task_state["cancel_requested_at"] = None
        _ALL_SETUP_TABLES = _MV_TABLES + [
            "app_response_cache",
            "app_user_permissions",
            "app_mv_refresh_state",
            "app_refresh_log",
            "app_settings",
        ]
        _create_task_state["table_progress"] = {t: "pending" for t in _ALL_SETUP_TABLES}
        _persist_task_state()
        background_tasks.add_task(_create_tables_task, target_catalog, target_schema, run_id=run_id)
        return {
            "status": "started",
            "run_id": run_id,
            "message": "Table creation started in background. Check /api/setup/status for progress.",
            "catalog": target_catalog,
            "schema": target_schema,
        }
    else:
        # Run synchronously (blocking)
        token = _db_user_token.set("")
        try:
            results = create_materialized_views(target_catalog, target_schema)
        finally:
            _db_user_token.reset(token)
        return {
            "status": "completed",
            "catalog": target_catalog,
            "schema": target_schema,
            "results": results,
        }


@router.post("/cancel-table-creation")
async def cancel_table_creation(request: Request) -> dict[str, Any]:
    """Cancel active setup SQL and leave the wizard ready for a clean retry."""
    await _require_setup_admin(request)
    _reconcile_task_state_from_disk()
    run_id = str(_create_task_state.get("run_id") or "")
    if _create_task_state.get("status") not in ("running", "cancelling") or not run_id:
        return {"status": "not_running", "cancelled_queries": 0}

    _request_task_cancel(run_id)
    _create_task_state["status"] = "cancelling"
    _create_task_state["phase"] = "cancelling"
    _create_task_state["error"] = None
    _create_task_state["cancel_requested_at"] = time.time()
    _persist_task_state()

    from server.db import cancel_sql_operation

    cancelled_queries = cancel_sql_operation(run_id)
    return {
        "status": "cancelling",
        "run_id": run_id,
        "cancelled_queries": cancelled_queries,
    }


def _create_tables_task(catalog: str, schema: str, *, run_id: str = ""):
    """Build and verify with existing app privileges, never the installer's identity."""
    logger.info(f"Starting background table creation for {catalog}.{schema}")

    def _cancelled() -> bool:
        return _is_cancel_requested(run_id)

    monitor_stop = threading.Event()

    def _monitor_cancel() -> None:
        from server.db import cancel_sql_operation

        while not monitor_stop.wait(0.25):
            if _cancelled():
                cancel_sql_operation(run_id)
                return

    cancel_monitor = threading.Thread(
        target=_monitor_cancel,
        daemon=True,
        name=f"setup-cancel-{run_id[:8]}",
    )
    cancel_monitor.start()

    def _finish_cancelled() -> None:
        _create_task_state.update(
            {
                "status": "cancelled",
                "error": None,
                "started_at": None,
                "started_at_epoch": None,
                "elapsed_seconds": None,
                "table_progress": {},
                "table_errors": {},
                "phase": "idle",
                "run_id": run_id,
                "cancel_requested_at": None,
            }
        )
        _persist_task_state()
        _clear_task_cancel(run_id)

    if not catalog or not schema:
        _create_task_state["status"] = "error"
        _create_task_state["error"] = (
            "Catalog and schema must be configured before creating tables."
        )
        _create_task_state["phase"] = "failed"
        _persist_task_state()
        monitor_stop.set()
        return

    token = _db_user_token.set("")
    try:
        if _cancelled():
            _finish_cancelled()
            return
        _create_task_state["phase"] = "creating_tables"
        _persist_task_state()

        def _on_table_event(table_name: str, event: str, detail: str | None = None) -> None:
            if _cancelled():
                return
            _create_task_state["table_progress"][table_name] = event
            if detail:
                _create_task_state["table_errors"][table_name] = _clean_sdk_error(detail)
            elif event != "error":
                _create_task_state["table_errors"].pop(table_name, None)
            _persist_task_state()

        results = create_materialized_views(
            catalog,
            schema,
            on_table_event=_on_table_event,
            should_cancel=_cancelled,
            operation_id=run_id,
        )
        logger.info(f"Table creation completed: {results}")
        if _cancelled() or results.get("__cancelled__"):
            _finish_cancelled()
            return

        # Bootstrap all config tables now that the SP has schema-level permissions.
        # Each has its own _ensure_* function that runs CREATE TABLE IF NOT EXISTS.
        from server.db import _ensure_response_cache_table
        from server.materialized_views import _ensure_refresh_state_table
        from server.routers.settings import (
            _ensure_app_settings_table,
            _ensure_permissions_table,
            _ensure_refresh_log_table,
        )

        _config_table_fns = [
            (
                "app_mv_refresh_state",
                lambda: _ensure_refresh_state_table(catalog, schema),
            ),
            ("app_response_cache", _ensure_response_cache_table),
            ("app_user_permissions", _ensure_permissions_table),
            ("app_refresh_log", _ensure_refresh_log_table),
            ("app_settings", _ensure_app_settings_table),
        ]
        _create_task_state["phase"] = "creating_config_tables"
        _persist_task_state()
        for _tname, _fn in _config_table_fns:
            if _cancelled():
                _finish_cancelled()
                return
            try:
                _create_task_state["table_progress"][_tname] = "running"
                _persist_task_state()
                _fn()
                _create_task_state["table_progress"][_tname] = "done"
                _create_task_state["table_errors"].pop(_tname, None)
                logger.info("%s table ensured during setup", _tname)
            except Exception as _te:
                _create_task_state["table_progress"][_tname] = "error"
                _create_task_state["table_errors"][_tname] = _clean_sdk_error(str(_te))
                logger.warning("Could not bootstrap %s during setup: %s", _tname, _te)
            _persist_task_state()

        all_errors = {
            k: v
            for k, v in results.items()
            if k != "__mv_timings__" and isinstance(v, str) and v.startswith("error:")
        }
        all_errors.update(
            {
                table: f"error: {detail}"
                for table, detail in _create_task_state["table_errors"].items()
            }
        )
        if all_errors:
            first_error = next(iter(all_errors.values()))
            _create_task_state["status"] = "error"
            _create_task_state["error"] = first_error.replace("error: ", "", 1)
            _create_task_state["phase"] = "failed"
            _persist_task_state()
            return

        _create_task_state["phase"] = "verifying"
        _persist_task_state()
        retry_delays = [0, 10, 20, 30]
        last_verify: dict = {}
        for delay in retry_delays:
            if _cancelled():
                _finish_cancelled()
                return
            if delay > 0:
                if monitor_stop.wait(delay):
                    return
                if _cancelled():
                    _finish_cancelled()
                    return
            last_verify = _verify_built_objects_as_sp(catalog, schema)
            logger.info(
                f"SP verification (delay +{delay}s): ok={last_verify['ok']} "
                f"failed={last_verify.get('failed', [])}"
            )
            if last_verify["ok"]:
                break

        if last_verify.get("ok"):
            _create_task_state["status"] = "done"
            _create_task_state["error"] = None
            _create_task_state["phase"] = "complete"
        else:
            failed = last_verify.get("failed", [])
            errors_map = last_verify.get("errors", {})
            first_fail = failed[0] if failed else "unknown"
            first_err = _clean_sdk_error(errors_map.get(first_fail, "SP cannot read table"))
            _create_task_state["status"] = "error"
            _create_task_state["phase"] = "failed"
            _create_task_state["error"] = (
                f"SP verification failed on `{first_fail}`: {first_err}. "
                "Retry table creation in 1-2 minutes if grants were just applied."
            )
            logger.error(f"Phase 3 verification failed: {_create_task_state['error']}")
        _persist_task_state()

    except Exception as e:
        if _cancelled():
            _finish_cancelled()
            return
        _create_task_state["status"] = "error"
        _create_task_state["error"] = _clean_sdk_error(str(e))
        _create_task_state["phase"] = "failed"
        _persist_task_state()
        logger.error(f"Table creation failed: {e}")
    finally:
        _db_user_token.reset(token)
        monitor_stop.set()


@router.post("/refresh-tables")
async def refresh_tables(
    request: Request,
    background_tasks: BackgroundTasks,
    catalog: str = Query(default=None, description="Target catalog"),
    schema: str = Query(default=None, description="Target schema"),
    run_in_background: bool = Query(default=True, description="Run in background"),
) -> dict[str, Any]:
    """Refresh all materialized view tables with latest data.

    This rebuilds all tables from scratch with current data.
    Should be run daily to keep data fresh.
    """
    await _require_setup_admin(request)
    cat, sch = get_catalog_schema()
    target_catalog = catalog or cat
    target_schema = schema or sch

    if run_in_background:
        background_tasks.add_task(_refresh_tables_task, target_catalog, target_schema)
        return {
            "status": "started",
            "message": "Table refresh started in background. Check /api/setup/status for progress.",
            "catalog": target_catalog,
            "schema": target_schema,
        }
    else:
        results = refresh_materialized_views(target_catalog, target_schema)
        return {
            "status": "completed",
            "catalog": target_catalog,
            "schema": target_schema,
            "results": results,
        }


def _refresh_tables_task(catalog: str, schema: str):
    """Background task to refresh tables."""
    logger.info(f"Starting background table refresh for {catalog}.{schema}")
    _create_task_state["table_progress"] = {t: "pending" for t in _MV_TABLES}

    def _on_table_event(table_name: str, event: str, _detail: str | None = None) -> None:
        _create_task_state["table_progress"][table_name] = event

    try:
        results = refresh_materialized_views(catalog, schema, on_table_event=_on_table_event)
        logger.info(f"Table refresh completed: {results}")
        # Invalidate the billing module's MV availability cache so the next KPI
        # request re-detects the now-existing tables instead of serving zeros for
        # up to 5 minutes (the cache TTL).
        try:
            from server.routers.billing import _mv_cache

            _mv_cache["available"] = None
            _mv_cache["checked_at"] = 0
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Table refresh failed: {e}")
    finally:
        # Always invalidate the Delta response cache — even on partial/failed refresh,
        # stale payloads should not continue serving when the underlying data has changed.
        try:
            from server.db import delta_cache_invalidate

            delta_cache_invalidate()
            logger.info("Delta response cache cleared after MV refresh")
        except Exception:
            pass


# ============================================================================
# AWS CUR Setup Endpoints
# ============================================================================


@router.get("/aws-cur/status")
async def get_aws_cur_status() -> dict[str, Any]:
    """Check the status of AWS CUR integration.

    Returns information about:
    - Available external locations that might contain CUR data
    - Existing CUR tables (bronze/silver/gold)
    - Whether the system is ready for CUR setup
    """
    from server.aws_cur_setup import check_cur_prerequisites, get_catalog_schema

    catalog, schema = get_catalog_schema()
    prerequisites = check_cur_prerequisites(catalog, schema)

    return {
        "catalog": catalog,
        "schema": schema,
        "external_locations": prerequisites["external_locations"],
        "existing_tables": prerequisites["existing_tables"],
        "tables_exist": len(prerequisites["existing_tables"]) == 3,
        "ready_for_setup": prerequisites["ready"],
        "status": "configured" if len(prerequisites["existing_tables"]) == 3 else "not_configured",
    }


@router.post("/aws-cur/create-tables")
async def create_aws_cur_tables(
    request: Request,
    background_tasks: BackgroundTasks,
    s3_path: str = Query(
        default=None, description="S3 path to CUR data (e.g., s3://bucket/cur-reports/)"
    ),
    catalog: str = Query(default=None, description="Target catalog"),
    schema: str = Query(default=None, description="Target schema"),
    load_data: bool = Query(default=False, description="Load data from S3 after creating tables"),
    run_in_background: bool = Query(default=True, description="Run in background"),
) -> dict[str, Any]:
    """Create AWS CUR medallion tables (bronze/silver/gold).

    This creates the table structure for processing AWS Cost and Usage Reports.

    Prerequisites:
    1. CUR 2.0 must be enabled in AWS Billing Console
    2. CUR data must be exported to S3 (Parquet format)
    3. Unity Catalog External Location must exist pointing to the CUR bucket
    4. Storage Credential must have read access to the S3 bucket

    Args:
        s3_path: S3 path where CUR data is stored (required if load_data=True)
        catalog: Target catalog for tables
        schema: Target schema for tables
        load_data: If True, also loads data from S3 into bronze table
        run_in_background: Run table creation in background
    """
    await _require_setup_admin(request)
    from server.aws_cur_setup import create_cur_tables, get_catalog_schema

    cat, sch = get_catalog_schema()
    target_catalog = catalog or cat
    target_schema = schema or sch

    if load_data and not s3_path:
        return {
            "status": "error",
            "message": "s3_path is required when load_data=True",
        }

    if run_in_background:
        background_tasks.add_task(
            _create_cur_tables_task, target_catalog, target_schema, s3_path, load_data
        )
        return {
            "status": "started",
            "message": "AWS CUR table creation started in background. Check /api/setup/aws-cur/status for progress.",
            "catalog": target_catalog,
            "schema": target_schema,
        }
    else:
        results = create_cur_tables(target_catalog, target_schema, s3_path, load_data)
        return {
            "status": "completed",
            "catalog": target_catalog,
            "schema": target_schema,
            "results": results,
        }


def _create_cur_tables_task(catalog: str, schema: str, s3_path: str | None, load_data: bool):
    """Background task to create CUR tables."""
    from server.aws_cur_setup import create_cur_tables

    logger.info(f"Starting background CUR table creation for {catalog}.{schema}")
    try:
        results = create_cur_tables(catalog, schema, s3_path, load_data)
        logger.info(f"CUR table creation completed: {results}")
    except Exception as e:
        logger.error(f"CUR table creation failed: {e}")


@router.post("/aws-cur/refresh")
async def refresh_aws_cur_tables(
    request: Request,
    background_tasks: BackgroundTasks,
    s3_path: str = Query(default=None, description="S3 path to CUR data"),
    catalog: str = Query(default=None, description="Target catalog"),
    schema: str = Query(default=None, description="Target schema"),
    run_in_background: bool = Query(default=True, description="Run in background"),
) -> dict[str, Any]:
    """Refresh AWS CUR tables with latest data.

    This incrementally loads new CUR data from S3 and refreshes
    the silver and gold tables.
    """
    await _require_setup_admin(request)
    from server.aws_cur_setup import get_catalog_schema, refresh_cur_tables

    cat, sch = get_catalog_schema()
    target_catalog = catalog or cat
    target_schema = schema or sch

    if run_in_background:
        background_tasks.add_task(_refresh_cur_tables_task, target_catalog, target_schema, s3_path)
        return {
            "status": "started",
            "message": "AWS CUR table refresh started in background.",
            "catalog": target_catalog,
            "schema": target_schema,
        }
    else:
        results = refresh_cur_tables(target_catalog, target_schema, s3_path)
        return {
            "status": "completed",
            "catalog": target_catalog,
            "schema": target_schema,
            "results": results,
        }


def _refresh_cur_tables_task(catalog: str, schema: str, s3_path: str | None):
    """Background task to refresh CUR tables."""
    from server.aws_cur_setup import refresh_cur_tables

    logger.info(f"Starting background CUR table refresh for {catalog}.{schema}")
    try:
        results = refresh_cur_tables(catalog, schema, s3_path)
        logger.info(f"CUR table refresh completed: {results}")
    except Exception as e:
        logger.error(f"CUR table refresh failed: {e}")


# ============================================================================
# Bootstrap Admin (called on first-run wizard completion)
# ============================================================================


@router.post("/bootstrap-admin")
async def bootstrap_admin(request: Request) -> dict[str, Any]:
    """Atomically claim the one-time administrator slot for a verified Apps caller."""
    from server.access_audit import roles_saved
    from server.auth import bootstrap_admin_atomic

    user_email, first_claim = await bootstrap_admin_atomic(request)
    if first_claim:
        # The singleton claim only writes the previously empty owner slot.
        roles_saved(user_email, {}, [("owner", user_email.strip().lower())], "bootstrap_admin")
    return {
        "status": "ok",
        "email": user_email,
        "role": "admin",
        "first_claim": first_claim,
    }


# ============================================================================
# Storage bootstrap
# ============================================================================


def _ensure_storage(catalog: str, schema: str = "") -> dict[str, Any]:
    """Use existing app privileges only. A denied lookup is not a missing object."""
    kind = "schema" if schema else "catalog"
    name = f"{catalog}.{schema}" if schema else catalog
    try:
        client = get_workspace_client()
        resource = client.schemas if schema else client.catalogs
        try:
            resource.get(name)
        except Exception as exc:
            error = _clean_sdk_error(str(exc)).lower()
            denied = ("permission", "denied", "forbidden", "unauthorized", "privilege", "403")
            missing = ("not found", "not_found", "does not exist", "no_such_", "404")
            if any(key in error for key in denied) or not any(key in error for key in missing):
                raise
            try:
                if schema:
                    resource.create(name=schema, catalog_name=catalog)
                else:
                    resource.create(name=catalog)
            except Exception as create_error:
                if "already exist" not in str(create_error).lower().replace("_", " "):
                    raise
            resource.get(name)
    except Exception as exc:
        guidance = _manual_access(catalog, schema)
        guidance["message"] = (
            f"Could not verify {kind} `{name}`: {_clean_sdk_error(str(exc))}. "
            f"{guidance['message']}\n{guidance['sql']}"
        ).strip()
        return {kind: name, **guidance}
    return {"ok": True, kind: name, "message": f"{kind.title()} `{name}` is ready."}


@router.post("/ensure-catalog")
async def ensure_catalog(request: Request) -> dict[str, Any]:
    await _require_setup_admin(request)
    catalog, _ = get_catalog_schema()
    if not catalog:
        raise HTTPException(status_code=400, detail="No catalog configured.")
    return await asyncio.to_thread(_ensure_storage, catalog)


@router.post("/ensure-schema")
async def ensure_schema(request: Request) -> dict[str, Any]:
    await _require_setup_admin(request)
    catalog, schema = get_catalog_schema()
    if not catalog or not schema:
        raise HTTPException(status_code=400, detail="No catalog/schema configured.")
    return await asyncio.to_thread(_ensure_storage, catalog, schema)


@router.post("/grant-catalog-access")
async def grant_catalog_access(request: Request) -> dict[str, Any]:
    await _require_setup_admin(request)
    catalog, schema = get_catalog_schema()
    if not catalog or not schema:
        raise HTTPException(status_code=400, detail="No catalog/schema configured.")
    guidance = _manual_access(catalog, schema)
    guidance["message"] += "\n" + guidance["sql"]
    return guidance


# ============================================================================
# Readiness Checks
# ============================================================================


class CheckStatus(str, Enum):
    HEALTHY = "healthy"
    NOT_CONFIGURED = "not_configured"
    TIMEOUT_STARTING = "timeout_starting"
    PERMISSION_DENIED = "permission_denied"
    INTERNAL_ERROR = "internal_error"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class WarehouseCheckResult:
    status: CheckStatus
    ok: bool
    message: str
    warehouse_id: str | None = None
    source: str | None = None


@dataclass
class TimedWarehouseCheckCache:
    result: WarehouseCheckResult
    expires_at: float

    def is_valid(self) -> bool:
        return time.monotonic() < self.expires_at


_CORE_TABLES = {"system.billing.usage", "system.billing.list_prices"}

_wh_check_lock = threading.Lock()
_wh_check_inflight: _Future | None = None
_wh_check_cache: TimedWarehouseCheckCache | None = None

# Short TTLs for transient states prevent repeated slow callers from pile-up.
_WH_TTL_BY_STATUS: dict[CheckStatus, int] = {
    CheckStatus.HEALTHY: 300,
    CheckStatus.PERMISSION_DENIED: 300,
    CheckStatus.NOT_CONFIGURED: 3600,
    CheckStatus.TIMEOUT_STARTING: 15,
    CheckStatus.INTERNAL_ERROR: 5,
    CheckStatus.UNAVAILABLE: 15,
}
_WH_CHECK_TIMEOUT = 30  # seconds the caller blocks waiting for a warehouse response

# Table checks run as SP — result doesn't vary by user, 5-min cache is safe.
_table_readiness_cache: dict[str, Any] | None = None
_table_readiness_cache_ts: float = 0.0
_table_readiness_verified_at: str | None = None
_TABLE_CACHE_TTL = 300


def _resolve_warehouse_config() -> tuple[str, str]:
    """Return (source, warehouse_id). Source is 'app_resource', 'http_path', or 'none'."""
    wh_env_id = os.getenv("DATABRICKS_WAREHOUSE_ID", "")
    http_path = os.getenv("DATABRICKS_HTTP_PATH", "")
    if wh_env_id:
        return "app_resource", wh_env_id
    if http_path and http_path.lower() != "auto":
        parts = http_path.strip("/").split("/")
        wh_id = parts[-1] if parts and parts[-1] != "warehouses" else ""
        return "http_path", wh_id
    return "none", ""


def _run_blocking_warehouse_check() -> WarehouseCheckResult:
    """Execute a test query as the SP. Runs inside a daemon thread.

    Classifies exceptions into typed CheckStatus so callers can apply the
    right cache TTL and surface a useful error message.
    Guards against misconfigured callers: returns NOT_CONFIGURED immediately
    if no warehouse is resolvable, instead of letting execute_query fail
    with an unhelpful connection error.
    """
    from server.db import _user_token, execute_query

    source, warehouse_id = _resolve_warehouse_config()
    if source == "none":
        return WarehouseCheckResult(
            status=CheckStatus.NOT_CONFIGURED,
            ok=False,
            message="No warehouse configured",
            source="none",
        )
    tok = _user_token.set("")
    try:
        execute_query("SELECT current_user()", no_cache=True)
        return WarehouseCheckResult(
            status=CheckStatus.HEALTHY,
            ok=True,
            message="",
            warehouse_id=warehouse_id,
            source=source,
        )
    except Exception as exc:
        msg = str(exc)
        logger.error("Warehouse readiness check failed: %s", msg, exc_info=True)
        lower = msg.lower()
        if any(
            kw in lower for kw in ("permission", "denied", "unauthorized", "forbidden", "privilege")
        ):
            status = CheckStatus.PERMISSION_DENIED
        elif any(
            kw in lower for kw in ("timeout", "timed out", "starting", "unavailable", "connection")
        ):
            status = CheckStatus.TIMEOUT_STARTING
        else:
            status = CheckStatus.INTERNAL_ERROR
        return WarehouseCheckResult(
            status=status, ok=False, message=msg, warehouse_id=warehouse_id, source=source
        )
    finally:
        _user_token.reset(tok)


def _cache_ttl_for_warehouse(result: WarehouseCheckResult) -> int:
    return _WH_TTL_BY_STATUS.get(result.status, 15)


def _get_cached_warehouse_check() -> WarehouseCheckResult | None:
    with _wh_check_lock:
        if _wh_check_cache is not None and _wh_check_cache.is_valid():
            return _wh_check_cache.result
        return None


def _set_cached_warehouse_check(result: WarehouseCheckResult) -> None:
    global _wh_check_cache
    ttl = _cache_ttl_for_warehouse(result)
    with _wh_check_lock:
        _wh_check_cache = TimedWarehouseCheckCache(
            result=result,
            expires_at=time.monotonic() + ttl,
        )


def _get_or_start_warehouse_check_future() -> _Future:
    """Single-flight: reuse in-flight future if one is already running."""
    global _wh_check_inflight
    with _wh_check_lock:
        if _wh_check_inflight is not None and not _wh_check_inflight.done():
            return _wh_check_inflight
        future: _Future = _Future()

        def _run(f=future):
            try:
                f.set_result(_run_blocking_warehouse_check())
            except Exception as exc:
                f.set_exception(exc)

        threading.Thread(target=_run, daemon=True, name="wh-check").start()
        _wh_check_inflight = future
        return future


def check_warehouse_readiness() -> WarehouseCheckResult:
    """Return a WarehouseCheckResult via cache → single-flight → timeout.

    NOT_CONFIGURED flows through the same cache path as other statuses so that
    the 3600s TTL is respected instead of re-reading env vars on every request.
    """
    from concurrent.futures import TimeoutError as _FutureTimeout

    cached = _get_cached_warehouse_check()
    if cached is not None:
        return cached
    future = _get_or_start_warehouse_check_future()
    try:
        result = future.result(timeout=_WH_CHECK_TIMEOUT)
    except _FutureTimeout:
        logger.warning(
            "Warehouse readiness timed out after %ds (may be starting up)", _WH_CHECK_TIMEOUT
        )
        result = WarehouseCheckResult(
            status=CheckStatus.TIMEOUT_STARTING,
            ok=False,
            message="Warehouse check timed out — warehouse may be starting up. Try re-checking once running.",
        )
    except Exception as exc:
        logger.error("Warehouse check future raised: %s", exc, exc_info=True)
        result = WarehouseCheckResult(
            status=CheckStatus.INTERNAL_ERROR,
            ok=False,
            message=str(exc),
        )
    _set_cached_warehouse_check(result)
    return result


def _uc_identifier(part: str) -> str:
    """Quote a single UC identifier part only when it requires backtick quoting."""
    if _re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", part):
        return part
    escaped = part.replace("`", "``")
    return f"`{escaped}`"


def _build_fix_sql(table: str, sp_client_id: str) -> str:
    """Readiness probes require table reads only."""
    if not sp_client_id:
        return ""
    parts = [_uc_identifier(part) for part in table.split(".")]
    sp = _grant_identifier(sp_client_id)
    lines = []
    if table == "system.access.audit":
        lines.append("-- Ask an account admin to enable the access schema before granting access.")
    if len(parts) == 3:
        lines.extend(
            [
                f"GRANT USE CATALOG ON CATALOG {parts[0]} TO {sp};",
                f"GRANT USE SCHEMA ON SCHEMA {parts[0]}.{parts[1]} TO {sp};",
            ]
        )
    lines.append(f"GRANT SELECT ON TABLE {'.'.join(parts)} TO {sp};")
    return "\n".join(lines)


def _check_table_as_sp(table: str) -> tuple[bool, str]:
    """Run check_table_access with the user token cleared (forces SP auth)."""
    from server.db import _user_token
    from server.routers.permissions import check_table_access

    tok = _user_token.set("")
    try:
        return check_table_access(table)
    finally:
        _user_token.reset(tok)


def _safe_table_check_result(table_name: str, future: _Future) -> tuple[bool, str, CheckStatus]:
    """Resolve a table check future and return (ok, error_msg, status_str).

    Logs full tracebacks for internal errors so they don't disappear silently.
    """
    try:
        ok, msg = future.result()
        if ok:
            return True, "", CheckStatus.HEALTHY
        lower = msg.lower()
        if any(
            kw in lower for kw in ("permission", "denied", "privilege", "unauthorized", "forbidden")
        ):
            return False, msg, CheckStatus.PERMISSION_DENIED
        # Unity Catalog returns "table/view not found" or "does not exist" instead of a
        # permission error when the SP lacks SELECT on a system table — it hides the table
        # from the SP's metadata view entirely. Treat this as a missing grant, not an
        # internal error, so the Fix button is shown and the cache TTL is appropriate.
        if table_name.startswith("system.") and any(
            kw in lower
            for kw in ("does not exist", "not found", "table or view not found", "no such")
        ):
            if table_name == "system.access.audit":
                clear_msg = (
                    "Audit log schema not enabled — an account admin must enable "
                    "System Tables > access schema in the Databricks Account Console, "
                    "then a metastore admin can run the GRANT below"
                )
            else:
                clear_msg = (
                    f"Missing SELECT grant — Unity Catalog hides `{table_name}` from the SP "
                    f"until a metastore admin runs the GRANT below"
                )
            return False, clear_msg, CheckStatus.PERMISSION_DENIED
        return False, msg, CheckStatus.INTERNAL_ERROR
    except Exception as exc:
        logger.error("Table check future for %s raised: %s", table_name, exc, exc_info=True)
        return False, str(exc), CheckStatus.INTERNAL_ERROR


def _build_warehouse_item(
    wh_result: WarehouseCheckResult, warehouse_id: str, sp_client_id: str
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": "SQL Warehouse",
        "description": "Service principal can execute queries on the configured warehouse",
        "category": "core",
        "source": wh_result.source or "none",
        "granted": wh_result.ok,
    }
    if not wh_result.ok:
        item["error"] = wh_result.message
        if wh_result.status == CheckStatus.PERMISSION_DENIED and sp_client_id and warehouse_id:
            item["error"] += (
                f" Ask the warehouse owner to verify CAN_USE for app service principal "
                f"{sp_client_id} on warehouse {warehouse_id} in warehouse permissions."
            )
    return item


def _calc_overall(
    core_tables_pass: bool,
    warehouse_pass: bool,
    enhanced_all_pass: bool,
    core_checks: list[dict],
) -> str:
    if core_tables_pass and warehouse_pass and enhanced_all_pass:
        return "ready"
    if core_tables_pass and warehouse_pass:
        return "core_ready"
    if core_tables_pass or any(c["granted"] for c in core_checks):
        return "needs_action"
    return "not_ready"


def _check_readiness_sync(bypass_cache: bool = False) -> dict[str, Any]:
    """Run all readiness checks as the SP and return a categorized result."""
    from concurrent.futures import as_completed

    from server.routers.permissions import REQUIRED_PERMISSIONS

    global _table_readiness_cache, _table_readiness_cache_ts, _table_readiness_verified_at

    if bypass_cache:
        reset_readiness_caches()

    sp_client_id = os.getenv("DATABRICKS_CLIENT_ID", "")
    _, warehouse_id = _resolve_warehouse_config()

    # Snapshot the table cache reference once — prevents TOCTOU if a concurrent
    # bypass_cache=True request calls reset_readiness_caches() between the
    # is-None check and the subsequent ["core"] / ["enhanced"] reads.
    cached_tables = _table_readiness_cache
    table_cache_valid = (
        cached_tables is not None
        and (time.monotonic() - _table_readiness_cache_ts) < _TABLE_CACHE_TTL
    )
    wh_cached = _get_cached_warehouse_check()

    # Both caches fresh — merge and return immediately without any blocking calls.
    if table_cache_valid and wh_cached is not None:
        wh_item = _build_warehouse_item(wh_cached, warehouse_id, sp_client_id)
        overall = _calc_overall(
            all(c["granted"] for c in cached_tables["core"]),  # type: ignore[index]
            wh_item["granted"],
            all(c["granted"] for c in cached_tables["enhanced"]),  # type: ignore[index]
            cached_tables["core"],  # type: ignore[index]
        )
        return {
            "overall": overall,
            "warehouse": wh_item,
            "core": cached_tables["core"],  # type: ignore[index]
            "enhanced": cached_tables["enhanced"],  # type: ignore[index]
            "sp_client_id": sp_client_id,
            "verified_at": _table_readiness_verified_at,
        }

    # Kick off the warehouse future before table checks so both run concurrently.
    source, _ = _resolve_warehouse_config()
    if source != "none" and wh_cached is None:
        _get_or_start_warehouse_check_future()

    if not table_cache_valid:
        with ThreadPoolExecutor(max_workers=len(REQUIRED_PERMISSIONS)) as pool:
            table_futures: dict = {
                pool.submit(_check_table_as_sp, perm["table"]): perm
                for perm in REQUIRED_PERMISSIONS
            }
            access_results: dict[str, tuple[bool, str, str]] = {}
            for future in as_completed(table_futures):
                perm = table_futures[future]
                ok, msg, status = _safe_table_check_result(perm["table"], future)
                access_results[perm["table"]] = (ok, msg, status)

        core_checks: list[dict] = []
        enhanced_checks: list[dict] = []
        for perm in REQUIRED_PERMISSIONS:
            ok, msg, _ = access_results[perm["table"]]
            is_core = perm["table"] in _CORE_TABLES
            check: dict[str, Any] = {
                "table": perm["table"],
                "name": perm["name"],
                "description": perm["description"],
                "required": perm["required"],
                "granted": ok,
                "category": "core" if is_core else "enhanced",
            }
            if not ok:
                check["fix_sql"] = _build_fix_sql(perm["table"], sp_client_id)
                if msg:
                    check["error"] = msg
            if is_core:
                core_checks.append(check)
            else:
                enhanced_checks.append(check)

        _table_readiness_cache = {
            "core": core_checks,
            "enhanced": enhanced_checks,
            "sp_client_id": sp_client_id,
        }
        _table_readiness_cache_ts = time.monotonic()
        from datetime import datetime, timezone

        _table_readiness_verified_at = datetime.now(timezone.utc).isoformat()
    else:
        # cached_tables snapshot taken above — safe from concurrent reset
        core_checks = cached_tables["core"]  # type: ignore[index]
        enhanced_checks = cached_tables["enhanced"]  # type: ignore[index]

    # Collect warehouse result — reuses the in-flight future started above.
    wh_result = check_warehouse_readiness()
    wh_item = _build_warehouse_item(wh_result, warehouse_id, sp_client_id)
    overall = _calc_overall(
        all(c["granted"] for c in core_checks),
        wh_item["granted"],
        all(c["granted"] for c in enhanced_checks),
        core_checks,
    )
    return {
        "overall": overall,
        "warehouse": wh_item,
        "core": core_checks,
        "enhanced": enhanced_checks,
        "sp_client_id": sp_client_id,
        "verified_at": _table_readiness_verified_at,
    }


def shutdown_readiness_executor() -> None:
    """Clear the in-flight warehouse check on shutdown.

    Previously shut down a ThreadPoolExecutor; now a no-op for the executor
    (warehouse check uses a daemon thread) but still clears the future reference.
    """
    global _wh_check_inflight
    with _wh_check_lock:
        _wh_check_inflight = None
    logger.info("Readiness executor shut down (daemon thread)")


def reset_readiness_caches() -> None:
    """Clear all readiness caches. Used in tests and forced re-check."""
    global \
        _table_readiness_cache, \
        _table_readiness_cache_ts, \
        _table_readiness_verified_at, \
        _wh_check_cache, \
        _wh_check_inflight
    with _wh_check_lock:
        _table_readiness_cache = None
        _table_readiness_cache_ts = 0.0
        _table_readiness_verified_at = None
        _wh_check_cache = None
        _wh_check_inflight = None


@router.get("/readiness")
async def get_readiness(refresh: bool = False) -> dict[str, Any]:
    """Structured readiness report for the setup wizard and Settings → Permissions.

    All checks run as the service principal regardless of auth_mode or request
    headers.  Cached with status-appropriate TTLs.  Pass ?refresh=true to force
    a live re-check.
    """
    import asyncio as _asyncio

    loop = _asyncio.get_running_loop()
    return await loop.run_in_executor(
        None,
        lambda: _check_readiness_sync(bypass_cache=refresh),
    )


@router.get("/list-workspaces")
async def list_workspaces() -> dict:
    """Return all workspaces in the account for the setup wizard workspace picker.

    Queries the app's own daily_workspace_breakdown table (already created by
    the time the wizard reaches this step) rather than system.access.workspaces_latest,
    which requires a separate schema grant the SP does not hold.
    """
    from server.db import execute_query, get_catalog_schema

    try:
        catalog, schema = get_catalog_schema()
        rows = await asyncio.to_thread(
            execute_query,
            f"""
            SELECT
                CAST(workspace_id AS STRING) AS workspace_id,
                MAX(workspace_name) AS workspace_name
            FROM `{catalog}`.`{schema}`.daily_workspace_breakdown
            WHERE workspace_id IS NOT NULL
            GROUP BY workspace_id
            ORDER BY MAX(workspace_name)
        """,
        )
        workspaces = []
        for r in rows or []:
            wid = r.get("workspace_id")
            if not wid:
                continue
            raw_name = (r.get("workspace_name") or "").strip()
            # A workspace with no real display name in billing history is one that
            # no longer exists in the account (deleted) — its name column was never
            # populated or was dropped. Flag it "historical" so the wizard can label
            # it instead of showing a bare workspace id that looks like a live one.
            historical = (not raw_name) or (raw_name == wid)
            workspaces.append(
                {
                    "id": wid,
                    "name": raw_name or wid,
                    "historical": historical,
                }
            )
        return {"workspaces": workspaces}
    except Exception as e:
        logger.warning("list-workspaces failed: %s", e)
        return {"workspaces": [], "error": str(e)}


@router.get("/list-catalogs")
async def list_catalogs() -> dict:
    """Catalogs the CURRENT USER can see, for the storage-step Browse picker.

    Uses the user's OAuth token (get_user_workspace_client) so the list reflects
    what they actually have access to — picking from it avoids typos, and typing a
    name the list does not contain is the signal that a brand-new catalog/schema is
    intended. Never throws: a failure returns an empty list plus an error string so
    the field stays usable (the user can always type a name in by hand).
    """
    from server.db import get_user_workspace_client

    def _list() -> list[str]:
        w = get_user_workspace_client()
        return [c.name for c in w.catalogs.list() if getattr(c, "name", None)]

    try:
        names = await asyncio.to_thread(_list)
        # Hide catalogs the app can never use as its storage location.
        hidden = {"system", "__databricks_internal", "samples"}
        return {"catalogs": sorted(n for n in names if n and n.lower() not in hidden)}
    except Exception as e:
        logger.warning("list-catalogs failed: %s", e)
        return {"catalogs": [], "error": _clean_sdk_error(str(e))}


@router.get("/list-schemas")
async def list_schemas(
    catalog: str = Query(..., description="Catalog to list schemas from"),
) -> dict:
    """Schemas in `catalog` the current user can see, for the Browse picker."""
    from server.db import get_user_workspace_client

    cat = (catalog or "").strip()
    if not cat:
        return {"catalog": "", "schemas": []}

    def _list() -> list[str]:
        w = get_user_workspace_client()
        return [s.name for s in w.schemas.list(catalog_name=cat) if getattr(s, "name", None)]

    try:
        names = await asyncio.to_thread(_list)
        return {
            "catalog": cat,
            "schemas": sorted(n for n in names if n and n.lower() != "information_schema"),
        }
    except Exception as e:
        logger.warning("list-schemas failed for %s: %s", cat, e)
        return {"catalog": cat, "schemas": [], "error": _clean_sdk_error(str(e))}


@router.get("/preflight-catalog")
async def preflight_catalog_endpoint(request: Request) -> dict:
    """Do not assume missing privileges will be repaired during table creation."""
    catalog, _ = get_catalog_schema()
    result = await asyncio.to_thread(_preflight_catalog_check, catalog)
    if catalog and not result["ok"]:
        result["message"] += (
            " Ask the catalog owner or an authorized grantor to verify the app's "
            "USE CATALOG permission, then retry."
        )
    return result


@router.get("/workspace-filter")
async def get_workspace_filter() -> dict:
    """Return the current workspace filter and whether it is locked (already configured during setup)."""
    settings_path = os.path.join(SETTINGS_DIR, "workspace_filter.json")
    import re as _re

    workspace_ids: list[str] = []
    try:
        with open(settings_path) as f:
            data = json.load(f)
        workspace_ids = [
            str(i)
            for i in data.get("workspace_ids", [])
            if _re.match(r"^[a-zA-Z0-9_\-\.]+$", str(i))
        ]
    except (FileNotFoundError, json.JSONDecodeError):
        pass

    # Locked = app_settings has a workspace_filter namespace row.
    locked = False
    try:
        from server.routers.settings import _load_settings_namespace

        durable = await asyncio.to_thread(
            _load_settings_namespace,
            "workspace_filter",
        )
        if durable is not None:
            locked = True
            if not workspace_ids and isinstance(durable.get("workspace_ids"), list):
                workspace_ids = [
                    str(i)
                    for i in durable["workspace_ids"]
                    if _re.match(r"^[a-zA-Z0-9_\-\.]+$", str(i))
                ]
    except Exception:
        pass

    return {"workspace_ids": workspace_ids, "locked": locked}


def restore_workspace_filter_from_delta() -> None:
    """Restore workspace filter from Delta to the settings file on startup.

    The .settings/ directory is ephemeral in Databricks Apps — wiped on every
    git deploy. This function reads the last-saved filter from its app_settings
    namespace and writes it back so workspace_filter.py can read it normally.
    Safe to call before that namespace exists on first deploy.
    """
    settings_path = os.path.join(SETTINGS_DIR, "workspace_filter.json")
    if os.path.exists(settings_path):
        return
    try:
        from server.routers.settings import restore_workspace_filter_from_delta as restore

        restore()
    except Exception as e:
        logger.warning("Workspace filter restore from Delta failed (non-fatal): %s", e)


@router.post("/save-workspace-filter")
async def save_workspace_filter(request: Request) -> dict:
    """Persist selected workspace IDs to .settings/workspace_filter.json and Delta. Admin only."""
    import re as _re
    import time as _time

    t0 = _time.monotonic()

    user_email = await _require_setup_admin(request)

    body = await request.json()
    raw_ids: list = body.get("workspace_ids", [])
    valid_ids = [str(i) for i in raw_ids if _re.match(r"^[a-zA-Z0-9_\-\.]+$", str(i))]
    logger.info(
        "save-workspace-filter: validated %d/%d ids (%.1fms)",
        len(valid_ids),
        len(raw_ids),
        (_time.monotonic() - t0) * 1000,
    )

    # Lock check — workspace filter is one-time, set during initial setup only
    try:
        from server.routers.settings import _load_settings_namespace

        durable = await asyncio.to_thread(
            _load_settings_namespace,
            "workspace_filter",
        )
        if durable is not None:
            raise HTTPException(
                status_code=409,
                detail="Workspace filter is already configured and cannot be changed after initial setup.",
            )
    except HTTPException:
        raise
    except Exception:
        pass  # Table doesn't exist yet — first save, proceed normally

    # Write to file (fast path for running workers)
    settings_path = os.path.join(SETTINGS_DIR, "workspace_filter.json")
    before = None
    try:
        with open(settings_path) as f:
            previous = json.load(f)
        if isinstance(previous, dict) and isinstance(previous.get("workspace_ids"), list):
            before = [str(item) for item in previous["workspace_ids"]]
    except (OSError, ValueError):
        pass
    try:
        os.makedirs(SETTINGS_DIR, exist_ok=True)
        with open(settings_path, "w") as f:
            json.dump({"workspace_ids": valid_ids}, f)
        elapsed_ms = (_time.monotonic() - t0) * 1000
        logger.info(
            "save-workspace-filter: wrote %s in %.1fms",
            settings_path,
            elapsed_ms,
        )
    except Exception as e:
        elapsed_ms = (_time.monotonic() - t0) * 1000
        logger.error(
            "save-workspace-filter: write failed after %.1fms — path=%s error=%s",
            elapsed_ms,
            settings_path,
            e,
        )
        raise HTTPException(status_code=500, detail=f"Failed to persist workspace filter: {e}")

    # Write to Delta (survives redeploys — restored to file on next startup)
    try:
        from server.routers.settings import save_workspace_filter_to_table

        await asyncio.to_thread(save_workspace_filter_to_table, valid_ids)
        logger.info(
            "save-workspace-filter: persisted to Delta in %.1fms", (_time.monotonic() - t0) * 1000
        )
    except Exception as e:
        try:
            os.remove(settings_path)
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            logger.warning(
                "save-workspace-filter: could not roll back local file after Delta failure: %s",
                cleanup_error,
            )
        logger.error("save-workspace-filter: durable Delta write failed: %s", e)
        raise HTTPException(
            status_code=503,
            detail=(
                "Workspace filter was not saved because durable Delta storage is "
                "unavailable. Retry after app storage is ready."
            ),
        ) from e

    from server.access_audit import scope_saved

    scope_saved(user_email, before, valid_ids, "delta")
    return {"saved": valid_ids}


def _record_drop_in_refresh_log() -> None:
    """Append a 'dropped' entry to mv_refresh_log.json and the Delta refresh log table."""
    import json as _json
    from datetime import datetime as _dt

    _log_path = os.path.join(
        os.path.dirname(__file__), "..", "..", ".settings", "mv_refresh_log.json"
    )
    drop_entry = {
        "timestamp": _dt.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "dropped",
        "duration_seconds": 0,
        "lookback_days": 0,
        "trigger": "manual",
    }
    try:
        with open(_log_path) as f:
            log = _json.load(f)
    except (FileNotFoundError, OSError, _json.JSONDecodeError):
        log = {}
    history = log.get("refresh_history", [])
    history.append(drop_entry)
    log["refresh_history"] = history[-10:]
    os.makedirs(os.path.dirname(_log_path), exist_ok=True)
    with open(_log_path, "w") as f:
        _json.dump(log, f)
    try:
        from server.routers.settings import save_refresh_log_to_delta

        save_refresh_log_to_delta(log)
    except Exception:
        pass
    # Invalidate the tables status cache so the next poll reflects empty tables
    try:
        import server.routers.settings as _settings_mod

        _settings_mod._tables_cache = None
        _settings_mod._tables_cache_ts = 0.0
    except Exception:
        pass
    # Invalidate debug cache so next diagnostics run re-checks
    try:
        import server.routers.debug as _debug_mod

        _debug_mod._debug_cache = None
        _debug_mod._debug_cache_ts = 0.0
    except Exception:
        pass


@router.delete("/drop-materialized-views")
async def drop_mvs(request: Request) -> dict:
    """Drop all app-managed materialized view tables. Irreversible — use with caution."""
    await _require_setup_admin(request)
    try:
        from server.db import get_catalog_schema

        catalog, schema = get_catalog_schema()
        results = drop_materialized_views(catalog, schema)
        all_dropped = all(v == "dropped" for v in results.values())
        _record_drop_in_refresh_log()
        return {"ok": all_dropped, "results": results, "catalog": catalog, "schema": schema}
    except Exception as e:
        logger.exception("drop_mvs: unhandled exception")
        return {"ok": False, "results": {}, "error": str(e)}


@router.get("/mv-overrides")
async def get_mv_overrides() -> dict:
    """Return current MV table name overrides and the default table names."""
    from server.db import get_catalog_schema, get_mv_table_overrides

    catalog, schema = get_catalog_schema()
    overrides = get_mv_table_overrides()
    tables = []
    for name in _MV_TABLES:
        default_path = f"{catalog}.{schema}.{name}"
        tables.append(
            {
                "logical_name": name,
                "default_path": default_path,
                "override_path": overrides.get(name, ""),
                "is_overridden": name in overrides,
            }
        )
    return {"tables": tables, "overrides": overrides}


@router.post("/mv-overrides")
async def save_mv_overrides(request: Request) -> dict:
    """Persist MV table name overrides. Send {} or omit a key to clear an override."""
    await _require_setup_admin(request)
    from server.auth import validate_uc_table_identifier
    from server.db import save_mv_table_overrides

    body = await request.json()
    overrides_raw: dict = body.get("overrides", {})
    if not isinstance(overrides_raw, dict):
        raise HTTPException(status_code=422, detail="overrides must be an object")
    unknown = sorted(set(overrides_raw) - set(_MV_TABLES))
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown materialized-view override keys: {', '.join(unknown)}",
        )
    valid: dict[str, str] = {}
    try:
        for key, value in overrides_raw.items():
            if value in ("", None):
                continue
            if not isinstance(value, str):
                raise ValueError(
                    f"Override for {key} must be a three-part Unity Catalog identifier"
                )
            valid[key] = validate_uc_table_identifier(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    save_mv_table_overrides(valid)
    return {"ok": True, "saved": valid, "cleared": [k for k in _MV_TABLES if k not in valid]}
