"""Cost Observability & Control (COC) - FastAPI Application"""

import asyncio
import concurrent.futures
import concurrent.futures.thread as _fut_thread
import logging
import os
import re
import threading
import time
import uuid
import weakref
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from server.report_access import ReportAccessMiddleware
from server.routers import (
    aiml,
    apps,
    aws_actual,
    azure_actual,
    billing,
    dbsql,
    debug,
    gcp_actual,
    health,
    permissions,
    settings,
    setup,
    tagging,
    user,
    users_groups,
    warehouse_health,
)
from server.version import APP_VERSION
from server.workspace_filter import (
    reset_include_historical_workspaces,
    set_include_historical_workspaces,
)

_request_id: ContextVar[str] = ContextVar("request_id", default="-")


def current_request_id() -> str:
    """Return the correlation ID for the current request context."""
    return _request_id.get()


def _install_request_id_record_factory() -> None:
    """Attach the current request ID to every log record."""
    current_factory = logging.getLogRecordFactory()
    if getattr(current_factory, "_cost_obs_request_id_factory", False):
        return

    def record_factory(*args, **kwargs):
        record = current_factory(*args, **kwargs)
        record.request_id = current_request_id()
        return record

    record_factory._cost_obs_request_id_factory = True
    logging.setLogRecordFactory(record_factory)


_install_request_id_record_factory()

# Configure structured logging
logging.basicConfig(
    level=logging.INFO,
    format=(
        "%(asctime)s - %(name)s - %(levelname)s "
        "[request_id=%(request_id)s] - %(message)s"
    ),
)

logger = logging.getLogger(__name__)


# ── Warehouse warming: bounded cold-gate recovery only ───────────────────────
# There is no periodic SQL keepalive or broad background prewarm. During the
# initial full-screen cold gate, the frontend may request one throttled SELECT 1
# after repeated REST health polls. This breaks the stopped-warehouse deadlock
# without continuously pinning serverless compute; normal health polls remain
# REST-only, and real dashboard queries take over once the probe succeeds.


class RequestContextMiddleware:
    """Set request-scoped database context while enforcing SP-only SQL.

    Implemented as a pure ASGI middleware (not BaseHTTPMiddleware) because
    BaseHTTPMiddleware runs call_next in a separate task context, which breaks
    ContextVar propagation to downstream request handlers.
    """

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _dashboard_cache_tag(path: str, query: dict[str, list[str]]) -> str | None:
        requested_tab = (query.get("tab") or [None])[0]
        if requested_tab in {"dbu", "sql", "infra", "optimizer", "kpis", "aiml", "apps", "tagging", "users-groups"}:
            return f"tab:{requested_tab}"
        if path.startswith("/api/aws-actual") or path.startswith("/api/azure-actual") or path.startswith("/api/gcp-actual"):
            return "tab:infra"
        if path.startswith("/api/sql/warehouse-health"):
            return "tab:optimizer"
        for prefix, tab in (
            ("/api/aiml", "aiml"),
            ("/api/apps", "apps"),
            ("/api/tagging", "tagging"),
            ("/api/dbsql", "sql"),
            ("/api/users-groups", "users-groups"),
            ("/api/billing/dashboard-bundle-fast", "dbu"),
            ("/api/billing/sku-breakdown", "dbu"),
            ("/api/billing/pipeline-objects", "dbu"),
            ("/api/billing/interactive-breakdown", "dbu"),
            ("/api/billing/etl-breakdown", "dbu"),
            ("/api/billing/infra-", "infra"),
            ("/api/billing/aws-costs", "infra"),
            ("/api/billing/kpis-bundle", "kpis"),
            ("/api/billing/spend-anomalies", "kpis"),
            ("/api/billing/platform-kpis", "kpis"),
            ("/api/billing/sql-breakdown", "sql"),
        ):
            if path.startswith(prefix):
                return f"tab:{tab}"
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            from server.db import (
                _request_cache_tag,
                _user_token,
                reset_source_labels,
                set_source_labels,
            )
            # SQL execution is service-principal-only. Forwarded user identity is
            # still read by route authorization, but OAuth credentials never enter
            # the database context.
            ctx_token = _user_token.set("")
            # Propagate the MV source-label selection (?source_labels=a,b) so MV
            # reads can be narrowed to the chosen sources. Absent/blank = all.
            sl_token = None
            workspace_history_token = None
            cache_tag_token = None
            try:
                qs = parse_qs(scope.get("query_string", b"").decode())
                # Repeated ?source_labels=a&source_labels=b — parse_qs returns the full
                # list, so labels may safely contain commas.
                labels = [x for x in qs.get("source_labels", []) if x and x.strip()]
                sl_token = set_source_labels(labels)
                include_history = qs.get("include_historical_workspaces", ["true"])[-1]
                workspace_history_token = set_include_historical_workspaces(
                    include_history.strip().lower() not in {"false", "0", "no"}
                )
                cache_tag_token = _request_cache_tag.set(
                    self._dashboard_cache_tag(scope.get("path", ""), qs)
                )
            except Exception:
                sl_token = set_source_labels([])
                workspace_history_token = set_include_historical_workspaces(True)
                cache_tag_token = _request_cache_tag.set(None)
            try:
                await self.app(scope, receive, send)
            finally:
                _user_token.reset(ctx_token)
                if sl_token is not None:
                    reset_source_labels(sl_token)
                if workspace_history_token is not None:
                    reset_include_historical_workspaces(workspace_history_token)
                if cache_tag_token is not None:
                    _request_cache_tag.reset(cache_tag_token)
        else:
            await self.app(scope, receive, send)


_SENSITIVE_EXCEPTION_VALUE = re.compile(
    r"(?i)\b(authorization|token|password|secret|api[_-]?key)"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
_BEARER_VALUE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_URL_VALUE = re.compile(r"https?://[^\s]+", re.IGNORECASE)


def _safe_exception_detail(exc: BaseException) -> str:
    """Return useful exception context with common credential shapes removed."""
    detail = str(exc).replace("\r", " ").replace("\n", " ")
    detail = _SENSITIVE_EXCEPTION_VALUE.sub(r"\1\2[redacted]", detail)
    detail = _BEARER_VALUE.sub("Bearer [redacted]", detail)
    detail = _URL_VALUE.sub("[redacted-url]", detail)
    return detail[:300] or "(no message)"


class RequestLoggingMiddleware:
    """Pure ASGI request logging with correlation IDs and unchanged errors."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = uuid.uuid4().hex
        request_id_token = _request_id.set(request_id)
        started_at = time.monotonic()
        status_code: int | None = None

        async def send_with_request_id(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        method = scope.get("method", "UNKNOWN")
        path = scope.get("path", "")
        client = scope.get("client")
        client_host = client[0] if client else "unknown"
        logger.info(
            "Request started method=%s path=%s client=%s",
            method,
            path,
            client_host,
        )
        try:
            await self.app(scope, receive, send_with_request_id)
        except BaseException as exc:
            duration_ms = (time.monotonic() - started_at) * 1000
            logger.error(
                "Request failed method=%s path=%s duration_ms=%.1f "
                "exception_type=%s exception=%s",
                method,
                path,
                duration_ms,
                type(exc).__name__,
                _safe_exception_detail(exc),
            )
            raise
        else:
            duration_ms = (time.monotonic() - started_at) * 1000
            logger.info(
                "Request completed method=%s path=%s status=%s duration_ms=%.1f",
                method,
                path,
                status_code if status_code is not None else "unknown",
                duration_ms,
            )
        finally:
            _request_id.reset(request_id_token)


def setup_and_check_warehouse():
    """Set up dedicated warehouse and log configuration.

    This function:
    1. Creates a dedicated Large serverless warehouse if needed (when DATABRICKS_HTTP_PATH is 'auto' or not set)
    2. Uses an existing warehouse if DATABRICKS_HTTP_PATH is configured
    3. Logs the warehouse configuration for verification
    """
    try:
        from server.db import get_workspace_client, setup_warehouse_connection

        # Set up the warehouse connection (creates dedicated warehouse if needed)
        http_path = setup_warehouse_connection()

        # Extract warehouse ID from HTTP path
        warehouse_id = http_path.split("/")[-1] if http_path else None

        if warehouse_id:
            try:
                w = get_workspace_client()
                warehouse = w.warehouses.get(warehouse_id)

                # Log warehouse configuration
                logger.info("=" * 60)
                logger.info("SQL Warehouse Configuration")
                logger.info("=" * 60)
                logger.info(f"  Name: {warehouse.name}")
                logger.info(f"  ID: {warehouse.id}")
                logger.info(f"  Size: {warehouse.cluster_size}")
                logger.info(f"  Type: {'Serverless' if warehouse.enable_serverless_compute else 'Pro'}")
                logger.info(f"  Min Clusters: {warehouse.min_num_clusters}")
                logger.info(f"  Max Clusters: {warehouse.max_num_clusters}")
                logger.info(f"  State: {warehouse.state}")
                logger.info(f"  Auto-Stop: {warehouse.auto_stop_mins} minutes")
                logger.info("=" * 60)

                # Check if warehouse is undersized for 14+ parallel queries
                recommended_size = "Large"
                size_order = ["2X-Small", "X-Small", "Small", "Medium", "Large", "X-Large", "2X-Large", "3X-Large", "4X-Large"]
                current_idx = size_order.index(warehouse.cluster_size) if warehouse.cluster_size in size_order else -1
                recommended_idx = size_order.index(recommended_size) if recommended_size in size_order else 4

                if current_idx < recommended_idx:
                    logger.warning(
                        f"⚠️  Warehouse '{warehouse.name}' is sized {warehouse.cluster_size}. "
                        f"Recommended: {recommended_size} or larger for optimal performance with 14+ parallel queries."
                    )
                else:
                    logger.info(f"✓ Warehouse size {warehouse.cluster_size} meets recommended size ({recommended_size})")

            except Exception as e:
                logger.warning(f"Could not fetch warehouse details: {e}")
        else:
            logger.warning("No warehouse ID found in DATABRICKS_HTTP_PATH")

    except Exception as e:
        logger.error(f"Warehouse setup failed: {e}")
        raise  # This is critical - we can't proceed without a warehouse


def _record_startup_skip_once(reason: str, *, blocked: bool = False) -> None:
    """Record one startup skip per pod, even when every uvicorn worker starts."""
    marker = "/tmp/cost-obs-startup-history-recorded"
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    except FileExistsError:
        return
    except OSError as e:
        logger.debug("Could not claim startup-history marker: %s", e)
        return
    try:
        from server.routers.settings import append_refresh_history, load_schedule_settings
        append_refresh_history(
            "blocked" if blocked else "skipped",
            "startup",
            lookback_days=load_schedule_settings().get("lookback_days", 180),
            note=reason,
            block_reason=reason if blocked else None,
        )
    except Exception as e:
        logger.debug("Could not record startup skip history: %s", e)


_STARTUP_UNIFIED_VIEWS_LOCK_PATH = "/tmp/cost-obs-unified-views-startup.lock"
_startup_unified_views_claim_file = None
_startup_unified_views_claim_pid: int | None = None


def _claim_startup_unified_views_worker(
    lock_path: str = _STARTUP_UNIFIED_VIEWS_LOCK_PATH,
) -> bool:
    """Elect one uvicorn worker for startup MV/unified-view maintenance.

    The winning worker retains the flock for its lifetime. Retaining it prevents
    a slower second worker from starting a duplicate rebuild after the first one
    has already completed and released the per-operation DDL lock.
    """
    global _startup_unified_views_claim_file, _startup_unified_views_claim_pid
    current_pid = os.getpid()
    if (
        _startup_unified_views_claim_file is not None
        and _startup_unified_views_claim_pid == current_pid
    ):
        return True
    if _startup_unified_views_claim_file is not None:
        # A pre-fork import can leave the parent's descriptor in every child.
        # Close the inherited copy and compete using a fresh open description.
        _startup_unified_views_claim_file.close()
        _startup_unified_views_claim_file = None
        _startup_unified_views_claim_pid = None

    import fcntl

    claim_file = open(lock_path, "a+")
    try:
        fcntl.flock(claim_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        claim_file.close()
        return False
    _startup_unified_views_claim_file = claim_file
    _startup_unified_views_claim_pid = current_pid
    return True


def _core_refresh_age_hours(
    catalog: str,
    schema: str,
    *,
    now=None,
) -> float:
    """Hours since the last successful core-table refresh, or infinity."""
    from datetime import datetime, timezone

    from server.db import execute_query

    current_time = now or datetime.now(timezone.utc)
    try:
        rows = execute_query(
            f"SELECT last_refresh_at "
            f"FROM `{catalog}`.`{schema}`.`app_mv_refresh_state` "
            "WHERE table_name = 'daily_usage_summary' LIMIT 1",
            no_cache=True,
        )
        raw = rows[0].get("last_refresh_at") if rows else None
        if raw is None:
            return float("inf")
        refreshed_at = (
            raw
            if isinstance(raw, datetime)
            else datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        )
        if refreshed_at.tzinfo is None:
            refreshed_at = refreshed_at.replace(tzinfo=timezone.utc)
        return max(
            0.0,
            (
                current_time.astimezone(timezone.utc)
                - refreshed_at.astimezone(timezone.utc)
            ).total_seconds()
            / 3600,
        )
    except Exception:
        return float("inf")


def setup_materialized_views():
    """Refresh materialized views post-deploy — only if setup is durably complete.

    Startup must never create tables for the first time. Initial table creation is
    exclusively the wizard's job (POST /api/setup/create-tables). This function
    only kicks off a background refresh when it can confirm that setup has already
    been completed durably (i.e. the core MV tables exist in the configured location).

    If config is invalid or setup is incomplete, startup logs the issue and skips
    — the wizard or a configuration fix is required before any writes happen.
    """
    try:
        from server.db import (
            StorageConfigurationError,
            get_catalog_schema,
            validate_app_storage_target,
        )
        from server.materialized_views import check_materialized_views_exist

        catalog, schema = get_catalog_schema()

        # No location configured (env/.settings/DBFS all empty — the GCP case where
        # DBFS is disabled and a redeploy wiped .settings) — try to auto-discover it
        # from where the app's MV tables already live, so the app self-heals instead
        # of showing "setup incomplete" with the tables sitting right there.
        if not catalog or not schema:
            try:
                from server.routers.setup import autodiscover_storage_location
                discovered = autodiscover_storage_location()
                if discovered:
                    catalog, schema = discovered
            except Exception as _disc_err:
                logger.warning("Storage auto-discovery skipped (non-fatal): %s", _disc_err)

        # Validate config before touching anything
        try:
            validate_app_storage_target(catalog, schema)
        except StorageConfigurationError as cfg_err:
            logger.critical(
                "Startup MV setup SKIPPED — invalid storage configuration: %s. "
                "Fix COST_OBS_CATALOG / COST_OBS_SCHEMA in the app environment and redeploy.",
                cfg_err,
            )
            _record_startup_skip_once(str(cfg_err), blocked=True)
            return

        logger.info(f"Checking durable setup state in {catalog}.{schema}...")

        # Derive setup completion from durable state — whether core MV tables exist.
        # Do NOT use setup_done.json (ephemeral, wiped on every git redeploy).
        from server.routers.setup import _CORE_REQUIRED_TABLES as _CORE_TABLES
        try:
            tables = check_materialized_views_exist(catalog, schema)
            setup_complete = all(tables.get(t, False) for t in _CORE_TABLES)
        except Exception as chk_err:
            logger.warning(f"Could not check MV table existence (non-fatal): {chk_err}")
            setup_complete = False

        if not setup_complete:
            logger.info(
                "Startup MV setup SKIPPED — core tables absent in %s.%s. "
                "Complete the setup wizard to create them.",
                catalog, schema,
            )
            _record_startup_skip_once(
                f"Core managed tables are absent in {catalog}.{schema}.",
                blocked=True,
            )
            return

        # Only one uvicorn worker may perform startup refresh/view maintenance.
        # This lifetime-held election lock also prevents a late-starting worker
        # from repeating a rebuild after the first worker has already finished.
        if not _claim_startup_unified_views_worker():
            logger.info(
                "Startup MV/unified-view maintenance SKIPPED — another worker owns it"
            )
            return

        # Tables durably exist — background refresh is safe, but skip if recently refreshed.
        # Refreshing on every restart hammers the warehouse during cold start. The nightly
        # scheduler handles regular refreshes; startup only refreshes if data is stale (>26h).
        # Read the last successful core refresh from durable refresh state. A
        # recent source usage_date is not evidence that the refresh itself ran.
        import threading
        _hours_since = _core_refresh_age_hours(catalog, schema)

        if _hours_since < 26:
            logger.info(
                "Startup MV refresh SKIPPED — last successful core refresh "
                "%.1fh ago (< 26h)",
                _hours_since,
            )
            _record_startup_skip_once(
                f"Core managed tables refreshed {_hours_since:.1f}h ago and do not need a startup rebuild."
            )
            # No base-table replacement is needed, so it is now safe to refresh
            # the persisted shared-source view definitions. The rebuild function
            # takes its own cross-process operation lock.
            try:
                from server.db import get_mv_sources

                if get_mv_sources():
                    from server.materialized_views import rebuild_unified_views

                    threading.Thread(
                        target=lambda: rebuild_unified_views(catalog, schema),
                        daemon=True,
                        name="startup-unified-views",
                    ).start()
                    logger.info(
                        "Rebuilding additional-MV-source union views after freshness check"
                    )
            except Exception as _uerr:
                logger.warning(
                    "Could not rebuild unified MV views on startup (non-fatal): %s",
                    _uerr,
                )
            return

        # Guard: only one process (worker or scheduler) may run a full MV rebuild
        # at a time. Without this, all 4 uvicorn workers race CREATE OR REPLACE
        # simultaneously on cold start and produce DELTA_METADATA_CHANGED /
        # DELTA_CONCURRENT_APPEND conflicts. Same lock file as the nightly
        # scheduler so the two paths also mutex against each other.
        import fcntl
        lock_path = "/tmp/cost-obs-mv-refresh.lock"

        def _bg_refresh():
            _bg_start = time.monotonic()
            try:
                with open(lock_path, "w") as lf:
                    try:
                        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        logger.info("Startup MV refresh SKIPPED — another worker (or the scheduler) is already refreshing")
                        return
                    try:
                        logger.info("Refreshing materialized views in background (post-deploy, data is stale)...")
                        from server.routers.settings import load_schedule_settings
                        lookback_days = load_schedule_settings().get("lookback_days", 180)
                        r = _run_mv_refresh(
                            lookback_days=lookback_days,
                            trigger="startup",
                        )
                        logger.info(
                            "Background MV refresh complete in %.1fs (%d result entries)",
                            time.monotonic() - _bg_start,
                            len(r),
                        )
                    finally:
                        fcntl.flock(lf, fcntl.LOCK_UN)
            except Exception as ex:
                logger.warning(f"Background MV refresh failed (non-fatal): {ex}")
        threading.Thread(target=_bg_refresh, daemon=True).start()
        logger.info(f"Materialized views exist — background refresh started (data was {_hours_since:.1f}h stale)")

    except Exception as e:
        logger.warning(f"Materialized views startup check failed (non-fatal): {e}")


def _run_mv_refresh(
    user_token: str | None = None,
    lookback_days: int = 180,
    force_full: bool = False,
    trigger: str | None = None,
) -> dict:
    """Run CREATE OR REPLACE TABLE for all MV tables. Returns results dict."""
    import time
    from datetime import datetime, timezone

    from server.db import _user_token as _db_user_token
    from server.db import get_catalog_schema_status
    from server.materialized_views import refresh_materialized_views
    from server.routers.settings import load_refresh_log, persist_refresh_log

    # Always run DDL as the service principal. The SP owns managed tables and
    # scheduled maintenance by design.
    ctx_tok = _db_user_token.set("")
    logger.info("MV refresh running as service principal (forced for DDL)")

    refresh_start = time.monotonic()
    start_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Capture trigger BEFORE force_full may be promoted by window-change detection.
    # A scheduled run that promotes to full due to a window change is still "scheduled".
    trigger = trigger or ("manual" if force_full else "scheduled")
    storage = get_catalog_schema_status()
    catalog, schema = storage["catalog"], storage["schema"]
    if not catalog or not schema:
        reason = storage.get("block_reason") or (
            "App storage location is not configured. Complete the setup wizard "
            "to enable rebuilds."
        )
        logger.info(
            "MV refresh BLOCKED — %s",
            reason,
        )
        blocked_log = {
            "last_attempt_utc": start_utc,
            "duration_seconds": 0,
            "status": "blocked",
            "block_reason": reason,
            "lookback_days": lookback_days,
        }
        try:
            persist_refresh_log(
                blocked_log,
                {
                    "timestamp": start_utc,
                    "status": "blocked",
                    "duration_seconds": 0,
                    "lookback_days": lookback_days,
                    "trigger": trigger,
                    "block_reason": reason[:500],
                },
            )
        finally:
            _db_user_token.reset(ctx_tok)
        return {"status": "blocked", "error": reason}

    results: dict = {}
    log_data: dict = {
        "last_refresh_utc": start_utc,
        "last_attempt_utc": start_utc,
        "duration_seconds": 0,
        "mv_timings": {},
        "status": "error",
        "error": "unknown",
        "block_reason": None,
    }
    try:
        # If lookback_days differs from the last run, force a full rebuild so the
        # incremental MERGE path doesn't silently ignore the extended window.
        # force_full=True when the caller explicitly requests it (e.g. UI Rebuild button).
        # Otherwise detect a window change from the log so the scheduled nightly refresh
        # auto-promotes to full rebuild when lookback_days was changed in Settings.
        if not force_full:
            prev_lookback = None
            try:
                prev_log = load_refresh_log()
                if prev_log:
                    prev_lookback = prev_log.get("lookback_days")
            except Exception:
                pass
            # If prev_lookback is unknown (no log) or differs, force full so the
            # incremental MERGE doesn't silently leave the table at the old window.
            if prev_lookback is None or prev_lookback != lookback_days:
                force_full = True
                reason = "no prior log" if prev_lookback is None else f"window changed {prev_lookback}→{lookback_days}"
                logger.info(f"Forcing full rebuild: {reason}")
        else:
            logger.info(f"Full rebuild forced by caller (lookback={lookback_days}d)")
        results = refresh_materialized_views(catalog, schema, lookback_days=lookback_days, force_full_rebuild=force_full)
        mv_timings = results.pop("__mv_timings__", {})
        duration = round(time.monotonic() - refresh_start, 1)
        failed = {k: v for k, v in results.items() if isinstance(v, str) and v.startswith("error:")}
        # "schema" or "error" in failed means a top-level failure (not per-table).
        total_failure = "schema" in failed or "error" in failed or (failed and len(failed) == len(results))
        log_data = {
            "last_refresh_utc": start_utc,
            "last_attempt_utc": start_utc,
            "duration_seconds": duration,
            "mv_timings": mv_timings,
            "status": "error" if total_failure else ("partial_error" if failed else "success"),
            "lookback_days": lookback_days,
            "block_reason": None,
            "error": None,
        }
        if failed:
            log_data["error"] = "; ".join(f"{k}: {v}" for k, v in failed.items())
            logger.error(f"MV refresh: {len(failed)} table(s) failed — {log_data['error']}")
        else:
            logger.info(f"MV refresh complete in {duration}s")
        # Invalidate caches so next request hits fresh MV data immediately
        try:
            from server.routers.billing import _mv_cache
            _mv_cache["available"] = None
            from server.db import clear_query_cache, delta_cache_invalidate
            clear_query_cache()
            delta_cache_invalidate()
        except Exception as cache_exc:
            logger.warning(f"Cache invalidation after MV refresh failed: {cache_exc}")
    except Exception as exc:
        duration = round(time.monotonic() - refresh_start, 1)
        log_data = {
            "last_refresh_utc": start_utc,
            "last_attempt_utc": start_utc,
            "duration_seconds": duration,
            "mv_timings": {},
            "status": "error",
            "error": str(exc)[:500],
            "lookback_days": lookback_days,
            "block_reason": None,
        }
        raise
    finally:
        _db_user_token.reset(ctx_tok)
        try:
            history_entry = {
                "timestamp": start_utc,
                "status": log_data.get("status", "error"),
                "duration_seconds": log_data.get("duration_seconds", 0),
                "lookback_days": lookback_days,
                "trigger": trigger,
            }
            if log_data.get("error"):
                history_entry["error"] = log_data["error"][:200]
            persist_refresh_log(log_data, history_entry)
        except Exception as log_exc:
            logger.warning(f"Failed to write MV refresh log: {log_exc}")

    return results


def startup_tasks():
    """Run all startup tasks: setup warehouse, setup MVs, warm cache, setup alerts."""
    # Step 0: Set up dedicated warehouse (creates Large serverless warehouse if needed)
    setup_and_check_warehouse()

    # Only an authorized operator provisions system schemas and grants.
    from server.db import read_dbfs_setup_complete
    from server.routers.setup import SETUP_DONE_FILE
    _setup_complete = os.path.exists(SETUP_DONE_FILE) or read_dbfs_setup_complete()
    # Step 0d: Restore refresh log from Delta (file is ephemeral, wiped on redeploy).
    # Must happen before setup_materialized_views() which reads the log for stale-check.
    try:
        from server.routers.settings import restore_refresh_log_from_delta
        restore_refresh_log_from_delta()
    except Exception as e:
        logger.warning(f"Refresh log restore failed (non-fatal): {e}")

    # Step 1: Create materialized views if needed
    setup_materialized_views()

    # Step 1b: Restore workspace filter from Delta (file is ephemeral, wiped on redeploy)
    try:
        from server.routers.setup import restore_workspace_filter_from_delta
        restore_workspace_filter_from_delta()
    except Exception as e:
        logger.warning(f"Workspace filter restore failed (non-fatal): {e}")

    # Step 6: Pre-warm permissions check (warms SDK auth + caches result for wizard)
    try:
        from server.routers.permissions import _check_permissions_sync
        logger.info("Pre-warming permissions check...")
        _check_permissions_sync()
        logger.info("Permissions pre-warm complete")
    except Exception as e:
        logger.warning(f"Permissions pre-warm failed (non-fatal): {e}")

    # Step 8: Pre-warm tables status cache so Settings panel loads instantly on first open.
    # Runs last — by this point the warehouse is warm and billing queries are cached.
    if _setup_complete:
        try:
            from server.routers.settings import _prewarm_tables_cache
            logger.info("Pre-warming tables status cache...")
            _prewarm_tables_cache()
            logger.info("Tables status cache pre-warm complete")
        except Exception as e:
            logger.warning(f"Tables status cache pre-warm failed (non-fatal): {e}")


# Max concurrent request-path SQL threads. High enough to handle bursty traffic
# across all endpoints; low enough to avoid overwhelming the warehouse connection pool.
_REQUEST_EXECUTOR_MAX_WORKERS = 20


class _DaemonThreadPoolExecutor(concurrent.futures.ThreadPoolExecutor):
    """ThreadPoolExecutor that creates daemon worker threads not tracked by atexit.

    Standard ThreadPoolExecutor blocks SIGTERM exit in two independent ways:
    (1) loop.shutdown_default_executor() calls executor.shutdown(wait=True), joining
        in-flight threads that may be mid-way through a 30-45 s SQL query.
    (2) concurrent.futures._python_exit() (registered via atexit) joins every thread
        in _threads_queues at interpreter shutdown — a second, separate barrier.

    This subclass fixes both:
    - _adjust_thread_count() spawns daemon threads and skips _threads_queues
      registration, so _python_exit() never sees them and they are killed
      automatically when the main thread exits.
    - shutdown() logs active thread count then uses wait=False so
      shutdown_default_executor() returns immediately instead of joining.
    """

    def _adjust_thread_count(self):
        def weakref_cb(_, q=self._work_queue):
            q.put(None)
        if len(self._threads) < self._max_workers:
            t = threading.Thread(
                target=_fut_thread._worker,
                args=(
                    weakref.ref(self, weakref_cb),
                    self._work_queue,
                    self._initializer,
                    self._initargs,
                ),
                name=f"{self._thread_name_prefix}_{len(self._threads)}",
                daemon=True,
            )
            t.start()
            self._threads.add(t)
            # Intentionally NOT added to _fut_thread._threads_queues:
            # _python_exit() only joins threads in that mapping, so omitting
            # here prevents the atexit barrier from blocking process exit.

    def shutdown(self, wait=True, *, cancel_futures=False):
        active = sum(1 for t in self._threads if t.is_alive())
        if active:
            logger.warning(
                "SIGTERM: abandoning %d in-flight daemon SQL thread(s) — "
                "they will be killed when the process exits",
                active,
            )
        super().shutdown(wait=False, cancel_futures=True)


async def _run_in_daemon_thread(fn):
    """Await fn() running in a daemon thread.

    Unlike loop.run_in_executor(), uses a daemon thread so long-running
    background work (MV refresh, cache prewarm) is automatically killed on
    SIGTERM, allowing the process to exit within the 15-second grace window.
    """
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

    def _target():
        try:
            loop.call_soon_threadsafe(fut.set_result, fn())
        except BaseException as exc:
            if not fut.done():
                loop.call_soon_threadsafe(fut.set_exception, exc)

    threading.Thread(target=_target, daemon=True).start()
    return await fut


def _as_utc_datetime(value: object) -> datetime | None:
    """Parse a persisted scheduler timestamp and normalize it to UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _last_successful_rebuild_dt(refresh_log: dict | None) -> datetime | None:
    """Return the durable timestamp of the latest successful rebuild."""
    if not refresh_log:
        return None

    successful: list[datetime] = []
    for entry in refresh_log.get("refresh_history") or []:
        if entry.get("status") != "success":
            continue
        # Older entries predate operation labels and are rebuilds by definition.
        if entry.get("operation", "rebuild") != "rebuild":
            continue
        timestamp = _as_utc_datetime(entry.get("timestamp"))
        if timestamp is not None:
            successful.append(timestamp)

    # Preserve compatibility with logs written before refresh_history existed,
    # but never treat an error/blocked attempt's last_refresh_utc as a success.
    if refresh_log.get("status") == "success":
        timestamp = _as_utc_datetime(refresh_log.get("last_refresh_utc"))
        if timestamp is not None:
            successful.append(timestamp)

    return max(successful, default=None)


def _latest_expected_scheduled_occurrence(
    now: datetime,
    frequency: str,
    hour_utc: int,
) -> datetime:
    """Return the most recent daily/weekly/monthly schedule slot in UTC."""
    now_utc = (
        now.replace(tzinfo=timezone.utc)
        if now.tzinfo is None
        else now.astimezone(timezone.utc)
    )
    hour = int(hour_utc)
    if not 0 <= hour <= 23:
        raise ValueError("hour_utc must be between 0 and 23")

    today_slot = now_utc.replace(hour=hour, minute=0, second=0, microsecond=0)
    normalized_frequency = "nightly" if frequency == "daily" else frequency
    if normalized_frequency == "nightly":
        return today_slot if today_slot <= now_utc else today_slot - timedelta(days=1)
    if normalized_frequency == "weekly":
        monday_slot = today_slot - timedelta(days=now_utc.weekday())
        return monday_slot if monday_slot <= now_utc else monday_slot - timedelta(days=7)
    if normalized_frequency == "monthly":
        month_slot = today_slot.replace(day=1)
        if month_slot <= now_utc:
            return month_slot
        previous_month_day = month_slot - timedelta(days=1)
        return previous_month_day.replace(
            day=1,
            hour=hour,
            minute=0,
            second=0,
            microsecond=0,
        )
    raise ValueError(f"Unsupported schedule frequency: {frequency}")


def _missed_scheduled_occurrence(
    now: datetime,
    frequency: str,
    hour_utc: int,
    last_successful_rebuild: datetime | None,
) -> datetime | None:
    """Return the due slot only when it has not been rebuilt successfully."""
    expected = _latest_expected_scheduled_occurrence(now, frequency, hour_utc)
    if last_successful_rebuild is None:
        return expected
    last_success_utc = (
        last_successful_rebuild.replace(tzinfo=timezone.utc)
        if last_successful_rebuild.tzinfo is None
        else last_successful_rebuild.astimezone(timezone.utc)
    )
    return expected if last_success_utc < expected else None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler."""
    # Replace the default executor so asyncio.to_thread() / run_in_executor(None, ...)
    # don't stall process exit at SIGTERM. asyncio.run() calls
    # loop.shutdown_default_executor() → executor.shutdown(wait=True) during cleanup;
    # the non-blocking override returns immediately, letting daemon threads die naturally.
    asyncio.get_running_loop().set_default_executor(
        _DaemonThreadPoolExecutor(
            max_workers=_REQUEST_EXECUTOR_MAX_WORKERS,
            thread_name_prefix="to-thread",
        )
    )

    # Warehouse setup runs synchronously before accepting requests so the
    # setup wizard immediately shows the correct warehouse on first load.
    # Everything else (MV creation, job scheduling, cache prewarm) runs in
    # the background and does not block the app from starting.
    try:
        from server.db import setup_warehouse_connection
        setup_warehouse_connection()
    except Exception as e:
        logger.warning(f"Warehouse setup during lifespan failed (non-fatal): {e}")

    # Restore refresh log from Delta synchronously BEFORE starting the scheduler.
    # startup_tasks also does this, but it runs in an executor thread and can lose
    # the race against the scheduler's first-iteration catch-up check — causing a
    # spurious "missed rebuild" catch-up on every pod restart/redeploy.
    try:
        from server.routers.settings import restore_refresh_log_from_delta
        restore_refresh_log_from_delta()
        logger.info("Refresh log restored from Delta (pre-scheduler)")
    except Exception as _rle:
        logger.warning("Pre-scheduler refresh log restore failed (non-fatal): %s", _rle)

    # Remaining startup tasks run in a daemon thread so SIGTERM can kill them
    # within the 15-second grace window without waiting for slow SQL connections.
    threading.Thread(target=startup_tasks, daemon=True, name="startup-tasks").start()

    # MV refresh scheduler — frequency/hour configurable via Settings > General.
    # Defaults: nightly at 05:00 UTC. Uses a file lock so only one worker fires.
    async def _daily_mv_refresh_loop():
        import fcntl

        first_iteration = True
        while True:
            try:
                from server.routers.settings import load_refresh_log, load_schedule_settings
                sched = await asyncio.to_thread(load_schedule_settings)
                # Clear first_iteration unconditionally so re-enabling later doesn't re-trigger catch-up
                is_first = first_iteration
                if first_iteration:
                    first_iteration = False

                if not sched.get("enabled", True):
                    await asyncio.sleep(3600)  # check again in 1h
                    continue

                hour_utc = sched.get("hour_utc", 5)
                frequency = sched.get("frequency", "nightly")
                now = datetime.now(timezone.utc)

                # On startup, compare the durable last success with the latest
                # expected slot. This catches a Tuesday start after Monday's
                # weekly slot and a later-month start after the first.
                if is_first:
                    refresh_log = await asyncio.to_thread(load_refresh_log)
                    last_success = _last_successful_rebuild_dt(refresh_log)
                    missed_slot = _missed_scheduled_occurrence(
                        now, frequency, hour_utc, last_success
                    )
                    if missed_slot is not None:
                        logger.info(
                            "Missed scheduled rebuild at %s — running catch-up now",
                            missed_slot.isoformat(),
                        )
                        lock_path = "/tmp/cost-obs-mv-refresh.lock"
                        try:
                            with open(lock_path, "w") as lf:
                                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                lookback_days = sched.get("lookback_days", 180)
                                await _run_in_daemon_thread(
                                    lambda: _run_mv_refresh(
                                        lookback_days=lookback_days,
                                        trigger="scheduled",
                                    )
                                )
                                logger.info("Catch-up rebuild complete")
                                fcntl.flock(lf, fcntl.LOCK_UN)
                        except BlockingIOError:
                            logger.info("Catch-up rebuild: another worker already running — skipping")
                        except Exception as _e:
                            logger.error(f"Catch-up rebuild failed: {_e}")
                        # Re-read now after potential rebuild
                        now = datetime.now(timezone.utc)

                next_run = now.replace(hour=hour_utc, minute=0, second=0, microsecond=0)
                if next_run <= now:
                    next_run += timedelta(days=1)
                wait = (next_run - now).total_seconds()
                logger.info(f"Next MV rebuild in {wait/3600:.1f}h ({frequency} at {hour_utc:02d}:00 UTC)")
                await asyncio.sleep(max(wait, 0))

                # Re-read settings in case they changed while sleeping
                sched = await asyncio.to_thread(load_schedule_settings)
                if not sched.get("enabled", True):
                    continue
                frequency = sched.get("frequency", "nightly")
                now = datetime.now(timezone.utc)

                # Compare against the latest expected occurrence rather than only
                # checking today's calendar date. This also catches a delayed
                # Tuesday wake-up after a missed Monday weekly slot.
                hour_utc = sched.get("hour_utc", 5)
                refresh_log = await asyncio.to_thread(load_refresh_log)
                last_success = _last_successful_rebuild_dt(refresh_log)
                due_slot = _missed_scheduled_occurrence(
                    now, frequency, hour_utc, last_success
                )
                if due_slot is None:
                    logger.info(
                        "Skipping rebuild — scheduled occurrence already completed successfully"
                    )
                    continue

                lock_path = "/tmp/cost-obs-mv-refresh.lock"
                try:
                    with open(lock_path, "w") as lf:
                        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        lookback_days = sched.get("lookback_days", 180)
                        logger.info(f"Running scheduled rebuild ({frequency}, lookback={lookback_days}d)...")
                        await _run_in_daemon_thread(
                            lambda: _run_mv_refresh(
                                lookback_days=lookback_days,
                                trigger="scheduled",
                            )
                        )
                        logger.info("Scheduled rebuild complete")
                        fcntl.flock(lf, fcntl.LOCK_UN)
                        # Evaluate cost-alert thresholds against the freshly-refreshed data
                        # and deliver breaches to Slack. Gated inside run_alert_check on a
                        # webhook being configured (configuring one is the opt-in), so this
                        # never posts unless the admin set it up.
                        try:
                            from server.alerting import run_alert_check
                            res = await _run_in_daemon_thread(lambda: run_alert_check(send=True))
                            if res.get("sent"):
                                logger.info("Nightly alert check: %d breach(es) posted to Slack", len(res.get("breaches", [])))
                        except Exception as _alert_exc:
                            logger.warning(f"Nightly alert check failed (non-fatal): {_alert_exc}")
                except BlockingIOError:
                    logger.info("Rebuild already running in another worker — skipping")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"MV rebuild scheduler error: {e}")
                await asyncio.sleep(3600)  # retry in 1h on unexpected error

    # NOTE: there is NO warehouse keepalive or warming task of any kind. Prior
    # designs (a 5-min keepalive ping loop, then an on-demand background warm)
    # both generated warehouse traffic with no user data behind it, pinning the
    # (often shared) serverless warehouse online and inflating cost. The warehouse
    # now warms solely as a side effect of real user queries; with no users it
    # auto-stops as intended.
    scheduler_task = asyncio.create_task(_daily_mv_refresh_loop())
    yield
    scheduler_task.cancel()
    try:
        from server.routers.setup import shutdown_readiness_executor
        shutdown_readiness_executor()
    except Exception as _e:
        logger.warning("Readiness executor shutdown failed (non-fatal): %s", _e)


app = FastAPI(
    title="Cost Observability & Control (COC)",
    description="Cost observability and analytics control dashboard",
    version=APP_VERSION,
    lifespan=lifespan,
)

# Request database context — SQL credentials remain service-principal-only.
app.add_middleware(RequestContextMiddleware)
app.add_middleware(ReportAccessMiddleware)

# CORS configuration - externalized for production
# Set CORS_ORIGINS env var for production (comma-separated list of origins)
cors_origins = os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins.split(","),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Requested-With"],
    expose_headers=["X-Request-ID"],
)

# Added last so it wraps CORS responses as well as routed requests.
app.add_middleware(RequestLoggingMiddleware)

# Include routers
app.include_router(health.router, prefix="/api", tags=["health"])
app.include_router(user.router, prefix="/api/user", tags=["user"])
app.include_router(billing.router, prefix="/api/billing", tags=["billing"])
app.include_router(setup.router, prefix="/api/setup", tags=["setup"])
app.include_router(aiml.router, prefix="/api/aiml", tags=["aiml"])
app.include_router(apps.router, prefix="/api/apps", tags=["apps"])
app.include_router(tagging.router, prefix="/api/tagging", tags=["tagging"])
app.include_router(aws_actual.router, prefix="/api/aws-actual", tags=["aws-actual"])
app.include_router(azure_actual.router, prefix="/api/azure-actual", tags=["azure-actual"])
app.include_router(gcp_actual.router, prefix="/api/gcp-actual", tags=["gcp-actual"])
app.include_router(dbsql.router, prefix="/api/dbsql", tags=["dbsql"])
app.include_router(permissions.router, prefix="/api/permissions", tags=["permissions"])
app.include_router(settings.router, prefix="/api/settings", tags=["settings"])
app.include_router(users_groups.router, prefix="/api/users-groups", tags=["users-groups"])
app.include_router(warehouse_health.router, prefix="/api/sql/warehouse-health", tags=["warehouse-health"])
app.include_router(debug.router, prefix="/api/debug", tags=["debug"])

# Serve static files in production.
# index.html must never be cached — it embeds content-hashed JS/CSS bundle
# filenames that change on every deploy. Browsers that cache the old index.html
# will try to load bundle files that no longer exist, breaking the app.
#
# BaseHTTPMiddleware doesn't reliably intercept responses from mounted StaticFiles
# sub-apps in all Starlette versions. Instead, explicit FileResponse routes are
# used for index.html so Cache-Control: no-cache is guaranteed.
# Content-hashed assets under /assets/ are served by StaticFiles and CAN be
# cached indefinitely (their filenames change when content changes).
static_dir = os.path.join(os.path.dirname(__file__), "..", "static")
if os.path.exists(static_dir):
    _index_path = os.path.join(static_dir, "index.html")
    _no_cache = {"Cache-Control": "no-cache, no-store, must-revalidate"}

    # Hashed assets — content-addressed, safe to cache indefinitely
    _assets_dir = os.path.join(static_dir, "assets")
    if os.path.exists(_assets_dir):
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

    # SPA catch-all: serve real static files (svg, png, css) directly;
    # everything else returns index.html with no-cache so deploys are
    # picked up on the next normal page load without a hard refresh.
    @app.get("/", include_in_schema=False)
    async def _serve_root():
        return FileResponse(_index_path, headers=_no_cache)

    @app.get("/{full_path:path}", include_in_schema=False)
    async def _serve_spa(full_path: str):
        static_root = os.path.realpath(static_dir)
        candidate = os.path.realpath(os.path.join(static_dir, full_path))
        if candidate.startswith(static_root + os.sep) and os.path.isfile(candidate):
            return FileResponse(candidate)
        return FileResponse(_index_path, headers=_no_cache)
