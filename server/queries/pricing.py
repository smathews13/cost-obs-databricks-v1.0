"""Shared Databricks SQL fragments for historical list-price attribution."""

from __future__ import annotations

TEMPORAL_PRICE_JOIN_MARKER = "/* TEMPORAL_LIST_PRICE_JOIN */"
CURRENT_PRICE_JOIN_MARKER = "/* CURRENT_LIST_PRICE_JOIN */"


import re

_CURRENT_PRICE_JOIN = re.compile(
    r"""LEFT\s+JOIN\s+system\.billing\.list_prices\s+p\s+
        ON\s+u\.sku_name\s*=\s*p\.sku_name\s+
        AND\s+u\.cloud\s*=\s*p\.cloud\s+
        AND\s+p\.price_end_time\s+IS\s+NULL""",
    re.IGNORECASE | re.VERBOSE,
)


def current_list_price_join(
    usage_alias: str = "u",
    price_alias: str = "p",
) -> str:
    """Live requests price usage at the list price in effect when it happened.

    Historically this returned only the current price row (the per-row LATERAL
    form was not used for live requests). It now returns the segment join,
    which applies the same rule as the gold tables using plain joins.
    """
    return temporal_segment_list_price_join(usage_alias, price_alias)


def rewrite_current_price_joins(sql: str) -> str:
    """Replace literal current-price-only joins with the effective-date join."""
    return _CURRENT_PRICE_JOIN.sub(temporal_segment_list_price_join(), sql)


def temporal_segment_list_price_join(
    usage_alias: str = "u",
    price_alias: str = "p",
) -> str:
    """Join one deterministic USD list price row in effect when usage occurred.

    Rule: among rows for the same account, SKU, cloud and usage unit whose
    window [price_start_time, price_end_time) contains the usage time, take the
    latest start; ties go to the earliest end, then the higher effective price.

    Implemented without a per-row correlated lookup: the (small) price table is
    cut into disjoint segments at every start and end boundary, each segment
    keeps its winning row, and usage equi-joins to the one segment containing
    its timestamp. Output columns match the previous form: pricing,
    price_start_time, price_end_time.
    """

    usage_ts = (
        f"COALESCE({usage_alias}.usage_start_time, CAST({usage_alias}.usage_date AS TIMESTAMP))"
    )
    return f"""LEFT JOIN (
  WITH usd_prices AS (
    SELECT account_id, sku_name, cloud, usage_unit, price_start_time, price_end_time, pricing
    FROM system.billing.list_prices
    WHERE currency_code = 'USD'
  ),
  price_bounds AS (
    SELECT account_id, sku_name, cloud, usage_unit, price_start_time AS bound FROM usd_prices
    UNION
    SELECT account_id, sku_name, cloud, usage_unit, price_end_time AS bound
    FROM usd_prices WHERE price_end_time IS NOT NULL
  ),
  price_segments AS (
    SELECT account_id, sku_name, cloud, usage_unit, bound AS segment_start,
      LEAD(bound) OVER (
        PARTITION BY account_id, sku_name, cloud, usage_unit ORDER BY bound
      ) AS segment_end
    FROM price_bounds
  ),
  segment_winners AS (
    SELECT
      s.account_id, s.sku_name, s.cloud, s.usage_unit, s.segment_start, s.segment_end,
      c.pricing, c.price_start_time, c.price_end_time,
      ROW_NUMBER() OVER (
        PARTITION BY s.account_id, s.sku_name, s.cloud, s.usage_unit, s.segment_start
        ORDER BY
          c.price_start_time DESC,
          COALESCE(c.price_end_time, TIMESTAMP '9999-12-31 23:59:59') ASC,
          COALESCE(c.pricing.effective_list.default, c.pricing.default, 0) DESC,
          COALESCE(c.pricing.default, 0) DESC,
          TO_JSON(c.pricing) DESC
      ) AS price_rank
    FROM price_segments s
    JOIN usd_prices c
      ON c.account_id = s.account_id
      AND c.sku_name = s.sku_name
      AND c.cloud = s.cloud
      AND c.usage_unit = s.usage_unit
      AND c.price_start_time <= s.segment_start
      AND (c.price_end_time IS NULL OR c.price_end_time > s.segment_start)
  )
  SELECT account_id, sku_name, cloud, usage_unit, segment_start, segment_end,
    pricing, price_start_time, price_end_time
  FROM segment_winners
  WHERE price_rank = 1
) {price_alias}
  ON {price_alias}.account_id = {usage_alias}.account_id
  AND {price_alias}.sku_name = {usage_alias}.sku_name
  AND {price_alias}.cloud = {usage_alias}.cloud
  AND {price_alias}.usage_unit = {usage_alias}.usage_unit
  AND {usage_ts} >= {price_alias}.segment_start
  AND ({price_alias}.segment_end IS NULL OR {usage_ts} < {price_alias}.segment_end)"""





def apply_current_list_price_join(sql: str) -> str:
    """Expand live-query price markers using the current price row."""
    return sql.replace(
        CURRENT_PRICE_JOIN_MARKER,
        current_list_price_join(),
    ).replace(
        TEMPORAL_PRICE_JOIN_MARKER,
        current_list_price_join(),
    )


def temporal_list_price_join(
    usage_alias: str = "u",
    price_alias: str = "p",
    *,
    include_account_id: bool = True,
    include_cloud: bool = True,
    include_usage_unit: bool = True,
) -> str:
    """Return a deterministic one-row temporal list-price join.

    Billing quantities are matched on every dimension available on both source
    contracts: account, SKU, cloud, usage unit, USD currency, and interval. Set
    a dimension flag to false only for a documented source projection that does
    not expose that column; never invent a replacement dimension.

    The usage
    start timestamp is in the half-open price interval [start, end); usage_date
    is only a defensive fallback. If source data contains overlapping rows, the
    most recently-started interval wins. ROW_NUMBER plus stable tie-breakers
    guarantees exactly one row and prevents overlap anomalies multiplying usage.
    """
    dimension_predicates = []
    if include_account_id:
        dimension_predicates.append(
            f"candidate.account_id = {usage_alias}.account_id"
        )
    if include_cloud:
        dimension_predicates.append(f"candidate.cloud = {usage_alias}.cloud")
    if include_usage_unit:
        dimension_predicates.append(
            f"candidate.usage_unit = {usage_alias}.usage_unit"
        )
    dimensions = "\n      AND ".join(dimension_predicates)
    if dimensions:
        dimensions = f"\n      AND {dimensions}"
    return f"""LEFT JOIN LATERAL (
  SELECT
    ranked.pricing,
    ranked.price_start_time,
    ranked.price_end_time
  FROM (
    SELECT
      candidate.pricing,
      candidate.price_start_time,
      candidate.price_end_time,
      ROW_NUMBER() OVER (
        ORDER BY
          candidate.price_start_time DESC,
          COALESCE(candidate.price_end_time, TIMESTAMP '9999-12-31 23:59:59') ASC,
          COALESCE(candidate.pricing.effective_list.default, candidate.pricing.default, 0) DESC,
          COALESCE(candidate.pricing.default, 0) DESC,
          TO_JSON(candidate.pricing) DESC
      ) AS price_rank
    FROM system.billing.list_prices candidate
    WHERE candidate.sku_name = {usage_alias}.sku_name{dimensions}
      AND candidate.currency_code = 'USD'
      AND COALESCE(
        {usage_alias}.usage_start_time,
        CAST({usage_alias}.usage_date AS TIMESTAMP)
      ) >= candidate.price_start_time
      AND (
        candidate.price_end_time IS NULL
        OR COALESCE(
          {usage_alias}.usage_start_time,
          CAST({usage_alias}.usage_date AS TIMESTAMP)
        ) < candidate.price_end_time
      )
  ) ranked
  WHERE ranked.price_rank = 1
) {price_alias} ON TRUE"""


def temporal_list_price_join_without_account(
    usage_alias: str = "u", price_alias: str = "p"
) -> str:
    """Safe variant for projections that genuinely omit ``account_id``.

    SKU, cloud, usage unit, USD currency, interval semantics, and deterministic
    row selection remain mandatory.
    """
    return temporal_list_price_join(
        usage_alias,
        price_alias,
        include_account_id=False,
    )


def apply_temporal_list_price_join(sql: str) -> str:
    """Replace every shared marker in a SQL template with the canonical join."""
    return sql.replace(TEMPORAL_PRICE_JOIN_MARKER, temporal_list_price_join())
