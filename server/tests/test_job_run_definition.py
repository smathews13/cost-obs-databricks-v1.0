"""Job runs and the success rate share one definition: distinct finished runs from system.lakeflow.job_run_timeline.
The old card divided timeline-slice successes by billing line items with a job_id (several per run), so a ~78%
success rate showed as ~27%."""
from server import queries

FINISHED = "COUNT(DISTINCT CASE WHEN result_state IS NOT NULL THEN run_id END) as total_runs"
SUCCEEDED = "COUNT(DISTINCT CASE WHEN result_state = 'SUCCEEDED' THEN run_id END) as successful_runs"


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def test_lakeflow_stats_count_distinct_runs():
    flat = _flat(queries.LAKEFLOW_JOB_STATS)
    assert FINISHED in flat and SUCCEEDED in flat


def test_platform_kpis_job_runs_come_from_lakeflow_runs():
    src = _flat(open(queries.__file__).read())
    assert "COALESCE(j.total_job_runs, 0) as total_job_runs" not in src
    assert "COALESCE(b.total_job_runs, 0) as total_job_runs" not in src
    assert src.count("COALESCE(jr.total_runs, 0) as total_job_runs") == 2
