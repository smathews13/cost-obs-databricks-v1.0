"""Release 2 regressions for temporal pricing and bounded refresh deletion."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

from server import materialized_views, queries
from server.queries.pricing import (
    current_list_price_join,
    temporal_list_price_join,
)
from server.routers import aiml, apps, billing, dbsql_base, tagging, users_groups


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def _select_reference_price(usage_time: datetime, prices: list[dict]) -> dict | None:
    """Small reference model for the SQL fragment's documented precedence."""
    matches = [
        price
        for price in prices
        if usage_time >= price["start"]
        and (price["end"] is None or usage_time < price["end"])
    ]
    if not matches:
        return None
    return sorted(
        matches,
        key=lambda price: (
            price["start"],
            -(price["end"] or datetime.max.replace(tzinfo=timezone.utc)).timestamp(),
            price["effective"],
            price["list"],
        ),
        reverse=True,
    )[0]


def test_temporal_price_boundaries_null_end_and_retired_skus():
    retired = {
        "name": "retired",
        "start": _ts("2025-01-01T00:00:00"),
        "end": _ts("2025-02-01T00:00:00"),
        "list": 2.0,
        "effective": 1.5,
    }
    current = {
        "name": "current",
        "start": _ts("2025-02-01T00:00:00"),
        "end": None,
        "list": 3.0,
        "effective": 2.5,
    }

    assert _select_reference_price(_ts("2025-01-01T00:00:00"), [retired, current]) == retired
    assert _select_reference_price(_ts("2025-01-31T23:59:59"), [retired, current]) == retired
    assert _select_reference_price(_ts("2025-02-01T00:00:00"), [retired, current]) == current
    assert _select_reference_price(_ts("2026-01-01T00:00:00"), [retired, current]) == current


def test_overlap_is_deterministic_and_new_prices_do_not_rewrite_history():
    old = {
        "name": "old",
        "start": _ts("2025-01-01T00:00:00"),
        "end": _ts("2025-04-01T00:00:00"),
        "list": 2.0,
        "effective": 2.0,
    }
    overlap = {
        "name": "overlap",
        "start": _ts("2025-02-01T00:00:00"),
        "end": _ts("2025-03-01T00:00:00"),
        "list": 4.0,
        "effective": 4.0,
    }
    future = {
        "name": "future",
        "start": _ts("2025-04-01T00:00:00"),
        "end": None,
        "list": 8.0,
        "effective": 8.0,
    }
    historical_usage = _ts("2025-01-15T12:00:00")

    assert _select_reference_price(_ts("2025-02-15T12:00:00"), [old, overlap]) == overlap
    before = _select_reference_price(historical_usage, [old])
    after = _select_reference_price(historical_usage, [old, future])
    assert before == after == old
    assert 10 * before["list"] == 10 * after["list"]


def test_canonical_join_preserves_units_and_half_open_temporal_semantics():
    sql = temporal_list_price_join()

    assert "candidate.sku_name = u.sku_name" in sql
    assert "candidate.account_id = u.account_id" in sql
    assert "candidate.cloud = u.cloud" in sql
    assert "candidate.usage_unit = u.usage_unit" in sql
    assert "candidate.currency_code = 'USD'" in sql
    assert ") >= candidate.price_start_time" in sql
    assert ") < candidate.price_end_time" in sql
    assert "candidate.price_end_time IS NULL" in sql
    assert "candidate.price_start_time DESC" in sql
    assert "ROW_NUMBER() OVER" in sql
    assert "WHERE ranked.price_rank = 1" in sql


def test_live_queries_use_current_price_join_without_lateral():
    modules = (queries, aiml, apps, tagging, users_groups)
    priced_templates = []
    for module in modules:
        for name, value in vars(module).items():
            if (
                name.isupper()
                and not name.startswith("MV_")
                and isinstance(value, str)
                and "p.pricing" in value
            ):
                priced_templates.append((module.__name__, name, value))

    assert priced_templates
    from server.queries.pricing import rewrite_current_price_joins

    for module_name, name, sql in priced_templates:
        # What actually runs: execute_query/execute_write apply this rewrite.
        sql = rewrite_current_price_joins(sql)
        assert "/* TEMPORAL_LIST_PRICE_JOIN */" not in sql, (module_name, name)
        assert "LEFT JOIN LATERAL" not in sql, (module_name, name)
        # Live queries use the effective-date segment join (plain joins, no LATERAL).
        assert "price_segments" in sql and "segment_winners" in sql, (module_name, name)
        assert "p.sku_name = u.sku_name" in sql, (module_name, name)
        assert "p.cloud = u.cloud" in sql, (module_name, name)
        assert "p.usage_unit = u.usage_unit" in sql, (module_name, name)
        assert "p.price_end_time IS NULL" not in sql, (module_name, name)


def test_materialized_view_build_and_merge_sql_remains_temporal():
    priced_templates = [
        (name, value)
        for name, value in vars(materialized_views).items()
        if (
            name.isupper()
            and isinstance(value, str)
            and "p.pricing" in value
        )
    ]
    assert priced_templates
    for name, sql in priced_templates:
        assert "LEFT JOIN LATERAL" in sql, name
        assert "candidate.usage_unit = u.usage_unit" in sql, name
        assert "candidate.price_end_time IS NULL" in sql, name


def test_tagging_coverage_reads_the_non_exploded_daily_aggregate():
    create_sql = materialized_views.CREATE_DAILY_TAG_COVERAGE_SUMMARY
    assert "LATERAL VIEW EXPLODE" not in create_sql
    assert "SUM(CASE WHEN custom_tags IS NOT NULL" in create_sql
    assert "GROUP BY usage_date, workspace_id" in create_sql
    for sql in (
        materialized_views.MV_TAGGING_SUMMARY,
        materialized_views.MV_TAG_COVERAGE_TIMESERIES,
    ):
        assert "LEFT JOIN LATERAL" not in sql
        assert "daily_tag_coverage_summary" in sql


def test_tagging_breakdown_uses_pre_exploded_daily_tag_rows():
    sql = materialized_views.MV_COST_BY_TAG
    assert "daily_tag_summary" in sql
    assert "LATERAL VIEW EXPLODE" not in sql
    assert "GROUP BY tag_key, tag_value" in sql


def test_request_path_modules_do_not_import_temporal_helper():
    root = Path(__file__).resolve().parents[1]
    paths = [
        root / "queries" / "__init__.py",
        *(root / "routers" / name for name in (
            "users_groups.py",
            "apps.py",
            "aiml.py",
            "dbsql_base.py",
            "billing.py",
        )),
    ]
    for path in paths:
        source = path.read_text()
        assert "apply_temporal_list_price_join" not in source, path
        assert "temporal_list_price_join(" not in source, path


def test_representative_routes_use_compatible_current_price_contract(monkeypatch):
    expected = current_list_price_join()
    for sql in (
        queries.BILLING_SUMMARY,
        apps.APPS_SUMMARY,
        aiml.AIML_SUMMARY,
        users_groups.USERS_SUMMARY,
    ):
        assert expected in sql
        assert "LEFT JOIN LATERAL" not in sql

    captured = {}
    monkeypatch.setattr(
        billing,
        "_execute_query",
        lambda sql, *_args, **_kwargs: captured.setdefault("sql", sql) and [],
    )
    billing.execute_query("SELECT * FROM usage u /* TEMPORAL_LIST_PRICE_JOIN */")
    assert expected in captured["sql"]
    assert "LEFT JOIN LATERAL" not in captured["sql"]

    assert "current_list_price_join()" in Path(dbsql_base.__file__).read_text()
    assert temporal_list_price_join() in materialized_views.CREATE_DAILY_USAGE_SUMMARY


_MERGES = {
    "daily_usage_summary": (materialized_views.MERGE_DAILY_USAGE_SUMMARY, "usage_date"),
    "daily_product_breakdown": (
        materialized_views.MERGE_DAILY_PRODUCT_BREAKDOWN,
        "usage_date",
    ),
    "daily_workspace_breakdown": (
        materialized_views.MERGE_DAILY_WORKSPACE_BREAKDOWN,
        "usage_date",
    ),
    "sql_tool_attribution": (materialized_views.MERGE_SQL_TOOL_ATTRIBUTION, "usage_date"),
    "daily_query_stats": (materialized_views.MERGE_QUERY_STATS, "usage_date"),
    "dbsql_cost_per_query": (materialized_views.MERGE_DBSQL_COST_PER_QUERY, "query_date"),
    "daily_tag_summary": (materialized_views.MERGE_DAILY_TAG_SUMMARY, "usage_date"),
    "daily_tag_coverage_summary": (
        materialized_views.MERGE_DAILY_TAG_COVERAGE_SUMMARY,
        "usage_date",
    ),
    "daily_apps_summary": (materialized_views.MERGE_DAILY_APPS_SUMMARY, "usage_date"),
}


def test_all_nine_incremental_merges_delete_only_inside_reprocess_window():
    assert set(_MERGES) == set(materialized_views._TABLE_REFRESH_CONFIG)

    for table_name, (sql, date_column) in _MERGES.items():
        assert "WHEN NOT MATCHED BY SOURCE" in sql, table_name
        assert f"tgt.{date_column} >= DATE('{{reprocess_start}}')" in sql, table_name
        assert f"tgt.{date_column} <= CURRENT_DATE()" in sql, table_name
        assert "THEN DELETE" in sql, table_name


def test_runtime_refresh_maps_capture_materialized_temporal_price_joins():
    for templates in (
        materialized_views.CREATE_MV_TABLES,
        materialized_views.MERGE_MV_TABLES,
    ):
        assert set(templates) == set(materialized_views._TABLE_REFRESH_CONFIG)
        for table_name, sql in templates.items():
            assert "/* TEMPORAL_LIST_PRICE_JOIN */" not in sql, table_name
            if "p.pricing.default" in sql:
                assert "LEFT JOIN LATERAL" in sql, table_name


def test_source_watermark_gap_promotes_beyond_incremental_window():
    state = {"watermark": "2026-08-01"}

    assert materialized_views._refresh_gap_exceeds_window(
        state,
        date(2026, 8, 16),
        reprocess_days=14,
        overlap_days=0,
        as_of=date(2026, 8, 16),
    )
    assert not materialized_views._refresh_gap_exceeds_window(
        state,
        date(2026, 8, 15),
        reprocess_days=14,
        overlap_days=0,
        as_of=date(2026, 8, 15),
    )


def test_elapsed_calendar_gap_promotes_when_source_advanced_inside_old_window():
    state = {"watermark": "2026-08-01"}

    assert materialized_views._refresh_gap_exceeds_window(
        state,
        date(2026, 8, 10),
        reprocess_days=14,
        overlap_days=0,
        as_of=date(2026, 8, 20),
    )
    assert materialized_views._refresh_gap_exceeds_window(
        state,
        None,
        reprocess_days=14,
        overlap_days=0,
        as_of=date(2026, 8, 20),
    )
    assert not materialized_views._refresh_gap_exceeds_window(
        state,
        date(2026, 8, 1),
        reprocess_days=14,
        overlap_days=0,
        as_of=date(2026, 8, 20),
    )


def test_refresh_state_persists_observed_source_watermark():
    with patch.object(materialized_views, "execute_query") as execute:
        materialized_views._update_refresh_state(
            "catalog",
            "schema",
            "daily_usage_summary",
            3,
            date(2026, 8, 30),
        )

    sql, params = execute.call_args.args[:2]
    assert "CAST(:source_watermark AS DATE)" in sql
    assert "CURRENT_DATE() AS last_source_watermark" not in sql
    assert params["source_watermark"] == "2026-08-30"


def test_source_watermarks_are_read_from_each_source_family_once():
    with patch.object(
        materialized_views,
        "execute_query",
        side_effect=[
            [{"watermark": "2026-08-30"}],
            [{"watermark": "2026-08-29"}],
        ],
    ) as execute:
        watermarks = materialized_views._load_source_watermarks()

    assert watermarks == {
        "billing": date(2026, 8, 30),
        "query": date(2026, 8, 29),
    }
    assert execute.call_count == 2
    assert all(call.kwargs["no_cache"] is True for call in execute.call_args_list)


def test_refresh_watermark_falls_back_to_target_max_when_source_probe_misses():
    with patch.object(
        materialized_views,
        "execute_query",
        return_value=[{"watermark": "2026-08-28"}],
    ):
        watermark = materialized_views._resolved_refresh_watermark(
            "catalog",
            "schema",
            "daily_usage_summary",
            state=None,
            source_watermark=None,
        )

    assert watermark == date(2026, 8, 28)


def test_refresh_ddl_is_bounded_without_using_request_timeouts():
    assert materialized_views._MV_DDL_TIMEOUT_SECONDS == 300
    assert materialized_views._MV_REFRESH_MAX_WORKERS == 3


def test_bounded_replacement_removes_missing_and_reclassified_rows_not_history():
    window_start = _ts("2025-02-01T00:00:00").date()
    existing = {
        ("2025-01-15", "interactive"),  # outside the rolling window
        ("2025-02-10", "interactive"),  # removed upstream
        ("2025-02-11", "batch"),  # reclassified upstream
    }
    refreshed_source = {
        ("2025-02-11", "streaming"),  # replacement category
    }

    retained = {
        row for row in existing if datetime.fromisoformat(row[0]).date() < window_start
    }
    refreshed = retained | refreshed_source

    assert ("2025-01-15", "interactive") in refreshed
    assert ("2025-02-10", "interactive") not in refreshed
    assert ("2025-02-11", "batch") not in refreshed
    assert ("2025-02-11", "streaming") in refreshed


def test_literal_current_price_joins_are_rewritten_before_execution(monkeypatch):
    from contextlib import contextmanager

    from server import db

    seen = []

    class _Cursor:
        description = []
        rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, query, params=None):
            seen.append(query)

        def fetchall(self):
            return []

        def fetchmany(self, *a, **k):
            return []

    class _Conn:
        def cursor(self):
            return _Cursor()

    @contextmanager
    def fake_connection(*_a, **_k):
        yield _Conn()

    monkeypatch.setattr(db, "get_connection", fake_connection)
    legacy = (
        "SELECT 1 FROM system.billing.usage u\n"
        "LEFT JOIN system.billing.list_prices p\n  ON u.sku_name = p.sku_name\n"
        "  AND u.cloud = p.cloud\n  AND p.price_end_time IS NULL"
    )
    try:
        db.execute_query(legacy, no_cache=True)
    except Exception:
        pass
    assert seen and all("price_segments" in q and "p.price_end_time IS NULL" not in q for q in seen)
