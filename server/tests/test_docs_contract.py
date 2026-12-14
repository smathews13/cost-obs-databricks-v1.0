"""Contracts for the canonical v1 documentation set."""

from __future__ import annotations

import re
from pathlib import Path

from server import db

ROOT = Path(__file__).resolve().parents[2]
CANONICAL_PUBLIC_REPO = "https://github.com/smathews13/cost-obs-databricks-v1.0"
V2_REPO = "https://github.com/smathews13/cost-obs-databricks-v2.0"

ACTIVE_DOCS = (
    ROOT / "README.md",
    ROOT / "docs/index.md",
    ROOT / "docs/deployment-guide.md",
    ROOT / "docs/PRE_DEPLOYMENT_CHECKLIST.md",
    ROOT / "docs/support-runbook.md",
    ROOT / "docs/post-deploy-smoke-check.md",
    ROOT / "docs/RELEASE_CHECKS.md",
    ROOT / "client/README.md",
    ROOT / "cost-obs-architecture.md",
    ROOT / "CHANGELOG.md",
)

HISTORICAL_INTERNAL_DOCS = (
    "docs/DEPLOYMENT_PLAN.md",
    "docs/INTEGRATION_SCOPE.md",
    "docs/PARALLEL_EXECUTION.md",
    "docs/PERFORMANCE_AUDIT.md",
    "docs/PERFORMANCE_OPTIMIZATION.md",
    "docs/PERFORMANCE_RESULTS.md",
    "docs/QUICK_START_OPTIMIZATION.md",
    "docs/dbsql_cost_architecture.md",
    "docs/dbsql_cost_comparison.md",
    "docs/dbsql_cost_recommendations.md",
    "docs/dbsql_cost_sql_snippets.md",
    "docs/feature_scope_proactive_alerts.md",
)


def _active_text() -> str:
    return "\n".join(path.read_text() for path in ACTIVE_DOCS)


def test_active_docs_use_one_release_identity_and_public_repository():
    text = _active_text()

    assert "v1.2 — 2026-08-27" in (ROOT / "README.md").read_text()
    assert "## v1.2 — 2026-08-27" in (ROOT / "CHANGELOG.md").read_text()
    assert CANONICAL_PUBLIC_REPO in text
    assert V2_REPO in text
    assert not re.search(r"https://github\.com/smathews13/cost-obs-databricks(?=[/`)\s])", text)
    assert "legacy, supported migration source" in text.lower()


def test_deployment_contract_matches_runtime_storage_and_access_model():
    guide = (ROOT / "docs/deployment-guide.md").read_text()
    architecture = (ROOT / "cost-obs-architecture.md").read_text()

    assert "Lakebase is **not** a v1 prerequisite" in guide
    assert "Serverless **Large**" in guide
    assert "Settings → Identity &" in guide
    assert "Databricks App ACLs" in guide
    assert "Unlisted users are restricted" in guide
    assert "defaults to Consumer" not in guide
    assert "SQL statement text" in guide
    assert "180, 365, 730, or 1,095" in guide
    assert "six calendar months" in guide
    assert "DELETE /api/setup/drop-materialized-views" in _active_text()
    assert "DELETE /api/setup/tables" not in _active_text()

    assert len(db.MV_UNIFIED_TABLE_NAMES) == 9
    assert "9 aggregates" in architecture
    assert "8 aggregates" not in architecture
    for table_name in db.MV_UNIFIED_TABLE_NAMES:
        assert f"`{table_name}`" in guide
        assert f"`{table_name}`" in architecture


def test_canonical_registry_keeps_historical_investigations_out_of_active_navigation():
    index = (ROOT / "docs/index.md").read_text()
    mirror_excludes = (ROOT / "mirror/publish-exclude.txt").read_text()
    active_link_targets = {
        target.split("#", 1)[0]
        for target in re.findall(r"!?\[[^\]]+\]\(([^)]+)\)", index)
        if not target.startswith(("http://", "https://", "#"))
    }

    for historical in HISTORICAL_INTERNAL_DOCS:
        assert historical in index
        assert historical in mirror_excludes
        assert historical not in active_link_targets


def test_architecture_artifact_drift_is_explicit_until_a_generator_exists():
    index = (ROOT / "docs/index.md").read_text()

    assert "They report eight" in index
    assert "aggregates and a setup-user SQL path" in index
    assert "No PDF generator, editable template, or reproducible render command exists" in index


def test_release_verification_is_runnable_from_internal_and_public_sources():
    release = (ROOT / "docs/RELEASE_CHECKS.md").read_text()

    assert "bash scripts/release-check.sh --full" in release
    assert "python -m pip install -e '.[dev]'" in release
    assert "python -m pytest -m 'not (external or integration)' server/tests" in release
    assert "bun install --frozen-lockfile --ignore-scripts" in release
    assert "bun run lint" in release
    assert "bun run typecheck" in release
    assert "bun run test:unit" in release
    assert "diff -qr ../static ../.release-static" in release


def test_all_active_local_markdown_links_resolve():
    markdown_link = re.compile(r"!?\[[^\]]+\]\(([^)]+)\)")

    for document in ACTIVE_DOCS:
        for target in markdown_link.findall(document.read_text()):
            if target.startswith(("#", "http://", "https://", "mailto:")):
                continue
            relative_target = target.split("#", 1)[0]
            assert (document.parent / relative_target).resolve().exists(), (
                document,
                target,
            )
