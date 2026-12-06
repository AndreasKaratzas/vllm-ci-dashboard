"""Ensure scripts/vllm is importable as 'vllm.ci.*' from tests/vllm/.

Without this, Python resolves 'vllm' to tests/vllm/ (this package)
instead of scripts/vllm/ where the CI modules live.
"""

# cspell:ignore nodeid
import json
import os
import sys
from pathlib import Path

# Insert scripts/ at the front of sys.path so 'from vllm.ci.models import ...'
# resolves to scripts/vllm/ci/models.py, not tests/vllm/.
_scripts_dir = str(Path(__file__).resolve().parent.parent.parent / "scripts")
if _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)

import pytest  # noqa: E402

from vllm import amd_queue_registry  # noqa: E402

# Unit tests run against frozen ci-infra routing, never the refreshed state file.
amd_queue_registry.REGISTRY_PATH = Path(__file__).with_name("fixtures") / "amd_queue_registry.json"

# Live-data tests by the publication surfaces whose files they read. The
# selector runs them and sends a failing test's surfaces back to last-known-good
# data. The most specific node wins. An empty set marks a test of derived or
# cross-surface output, which falls every surface back; ``BY_PATH`` routes a
# file-parametrized test by the file it was given.
BY_PATH = frozenset({"<path>"})
_CORE = frozenset({"ci_core"})
_CORE_ANALYTICS = frozenset({"ci_analytics", "ci_core"})
_HOME = frozenset({"github_home"})
LIVE_DATA_TEST_SURFACES: dict[str, frozenset[str]] = {
    "test_dashboard_smoke.py::TestDataFetchContract": frozenset(),
    "test_data_freshness.py::TestDashboardSiteFiles": frozenset(),
    "test_data_freshness.py::TestProjectDataFreshness": _HOME,
    "test_data_freshness.py::TestCIDataFreshness::test_amd_test_matrix_exists": frozenset({"ci_core"}),
    "test_data_freshness.py::TestCIDataFreshness::test_amd_test_matrix_fresh": frozenset({"ci_core"}),
    "test_data_freshness.py::TestCIDataFreshness::test_analytics_exists": frozenset({"ci_analytics"}),
    "test_data_freshness.py::TestCIDataFreshness::test_ci_health_exists": frozenset({"ci_core"}),
    "test_data_freshness.py::TestCIDataFreshness::test_ci_health_fresh": frozenset({"ci_core"}),
    "test_data_freshness.py::TestCIDataFreshness::test_ci_health_has_amd_build": frozenset({"ci_core"}),
    "test_data_freshness.py::TestCIDataFreshness::test_workload_mapping_exists": frozenset({"queue_workload"}),
    "test_data_freshness.py::TestCIDataFreshness::test_workload_mapping_fresh_and_window_current": frozenset({"queue_workload"}),
    "test_data_freshness.py::TestQueueDataFreshness::test_latest_snapshot_fresh": frozenset({"queue"}),
    "test_data_freshness.py::TestQueueDataFreshness::test_latest_snapshot_valid": frozenset({"queue"}),
    "test_data_freshness.py::TestQueueDataFreshness::test_queue_data_not_empty": frozenset({"queue"}),
    "test_data_freshness.py::TestQueueDataFreshness::test_queue_lifecycle_aggregate_fresh": frozenset({"queue_lifecycle"}),
    "test_data_freshness.py::TestQueueDataFreshness::test_queue_lifecycle_exists": frozenset({"queue_lifecycle"}),
    "test_data_freshness.py::TestQueueDataFreshness::test_queue_timeseries_exists": frozenset({"queue"}),
    "test_data_integrity.py::TestAnalyticsData": frozenset({"ci_analytics"}),
    "test_data_integrity.py::TestAnalyticsData::test_ci_analytics_not_blank_when_amd_test_results_exist": (
        frozenset({"ci_analytics", "ci_core"})
    ),
    "test_data_integrity.py::TestCIHealthData": frozenset({"ci_core"}),
    "test_data_integrity.py::TestFrontendFiles::test_queue_stats_computable_from_builds": frozenset({"ci_analytics"}),
    "test_data_integrity.py::TestNoConflictMarkers": BY_PATH,
    "test_data_integrity.py::TestSiteAssembly": frozenset(),
    "test_data_schemas.py::TestAllJsonIsValid": frozenset(),
    "test_data_schemas.py::TestAmdTestMatrix": frozenset({"ci_core"}),
    "test_data_schemas.py::TestAnalytics": frozenset({"ci_analytics"}),
    "test_data_schemas.py::TestCiHealth": frozenset({"ci_core"}),
    "test_data_schemas.py::TestConfigParity": frozenset({"ci_core"}),
    "test_data_schemas.py::TestDnsFailures": frozenset({"dns_health"}),
    "test_data_schemas.py::TestDockerBuilds": frozenset({"docker_builds"}),
    "test_data_schemas.py::TestFailureTrends": frozenset({"ci_core"}),
    "test_data_schemas.py::TestFlakyTests": frozenset({"ci_core"}),
    "test_data_schemas.py::TestOpenAmdDurationRegressionIssues": frozenset(),
    "test_data_schemas.py::TestOpenCiMainFailureIssues": frozenset(),
    "test_data_schemas.py::TestProjectTestResults": frozenset({"ci_core"}),
    "test_data_schemas.py::TestQueueJobs": frozenset({"queue"}),
    "test_data_schemas.py::TestQueueLifecycle": frozenset({"queue_lifecycle"}),
    "test_data_schemas.py::TestQueueTimeseries": frozenset({"queue"}),
    "test_data_schemas.py::TestWorkloadMapping": frozenset({"queue_workload"}),
    "test_number_correctness.py::TestBuildStateIntegrity": frozenset({"ci_core"}),
    "test_number_correctness.py::TestCurrentMiExecutionScope": _CORE,
    "test_number_correctness.py::TestGroupCountCorrectness": frozenset({"ci_core"}),
    "test_number_correctness.py::TestLogParserJobStateOverride": frozenset({"ci_core"}),
    "test_number_correctness.py::TestNormalizationInvariants": _CORE,
    "test_number_correctness.py::TestShardBasesSync": _CORE,
    "test_number_correctness.py::TestSkipPatternsCompleteness": _CORE,
    "test_ops_v2_frontend.py::test_current_amd_health_keeps_latest_and_retained_counts_distinct": _CORE,
    "test_ops_v2_frontend.py::test_current_architecture_signal_rows_sort_nonpassing_before_passes": _CORE,
    "test_ops_v2_frontend.py::test_current_group_history_has_main_and_nightly_evidence": _CORE_ANALYTICS,
    "test_ops_v2_frontend.py::test_current_main_ci_amd_health_and_recent_latency_reconcile": _CORE_ANALYTICS,
    "test_ops_v2_frontend.py::test_current_omni_counts_and_history_reconcile": frozenset({"queue_omni"}),
    "test_ops_v2_frontend.py::test_current_operations_payloads_are_bounded": frozenset(),
    "test_org_summary.py::test_published_org_summary_has_consistent_denominators": _CORE,
    "test_perf_eval_dashboard.py::TestPerfEvalDataContract": frozenset({"perf_eval"}),
    "test_publication_policy.py::test_every_committed_frontend_data_asset_is_publicly_allowlisted": frozenset(),
    "test_publication_policy.py::test_production_manifest_matches_current_operation_sections": frozenset(),
    "test_publication_policy.py::test_production_site_materializes_bounded_public_analytics": frozenset({"ci_analytics"}),
    "test_queue_automation.py::TestIntervalFilteringLogic": frozenset({"queue"}),
    "test_queue_automation.py::TestQueueTimeseriesSchema": frozenset({"queue"}),
    "test_queue_automation.py::TestQueueViewContract::test_queue_source_percentile_ordering": frozenset({"queue"}),
    "test_rendering_data.py::TestJSRenderingSafety": frozenset({"ci_core"}),
    "test_rendering_data.py::TestNoJobStateMismatch": frozenset({"ci_core"}),
    "test_rendering_data.py::TestProjectsTab": _HOME,
    "test_rendering_data.py::TestVLLMCIData": frozenset({"ci_core"}),
    "test_supported_evidence_links.py::TestLinksNoRedirect": frozenset(),
}

# Cross-view contracts on upstream-derived data: a failure publishes the fresh
# surfaces flagged as degraded instead of falling them back.
LIVE_DATA_CONSISTENCY_TESTS = frozenset({
    "test_data_schemas.py::TestQueueLifecycle::test_top_level_and_exact_scope",
    "test_data_schemas.py::TestWorkloadMapping::test_hourly_and_daily_ranges_match_declared_coverage",
    "test_data_schemas.py::TestWorkloadMapping::test_top_level_and_scope_schema",
    "test_number_correctness.py::TestGroupCountCorrectness::test_ci_health_group_counts_match_jsonl",
    "test_number_correctness.py::TestGroupCountCorrectness::test_commit_aligned_definition_families_match_runtime_groups",
    "test_number_correctness.py::TestGroupCountCorrectness::test_per_hw_test_counts_match_jsonl",
    "test_ops_v2_frontend.py::test_current_group_history_has_main_and_nightly_evidence",
    "test_ops_v2_frontend.py::test_current_main_ci_amd_health_and_recent_latency_reconcile",
    "test_ops_v2_frontend.py::test_current_omni_counts_and_history_reconcile",
    "test_org_summary.py::test_published_org_summary_has_consistent_denominators",
})

# Public-safety contracts: a failure falls its surfaces back like any other, but
# publication stops if the last-known-good data fails it too.
LIVE_DATA_SAFETY_TESTS = frozenset({
    "test_data_schemas.py::TestDnsFailures::test_public_payload_has_no_log_or_url_fields",
    "test_data_schemas.py::TestWorkloadMapping::test_query_is_bounded_and_contains_no_raw_records",
    "test_publication_policy.py::test_every_committed_frontend_data_asset_is_publicly_allowlisted",
    "test_publication_policy.py::test_production_site_materializes_bounded_public_analytics",
})


def _node_keys(nodeid: str) -> list[str]:
    parts = nodeid.split("[", 1)[0].split("::")
    parts[0] = Path(parts[0]).name
    return ["::".join(parts[:end]) for end in range(len(parts), 1, -1)]


def live_data_test_surfaces(nodeid: str) -> frozenset[str] | None:
    """Surfaces a live-data test reads; empty if it has no single owner, None if unmapped."""
    for key in _node_keys(nodeid):
        surfaces = LIVE_DATA_TEST_SURFACES.get(key)
        if surfaces is BY_PATH:
            from vllm.publication_surfaces import surface_for_path

            owner = surface_for_path(nodeid.partition("[")[2].rstrip("]"))
            return frozenset({owner}) if owner else frozenset()
        if surfaces is not None:
            return surfaces
    return None


def live_data_test_kind(nodeid: str) -> str:
    """How a failing live-data test degrades publication."""
    key = _node_keys(nodeid)[0]
    if key in LIVE_DATA_SAFETY_TESTS:
        return "safety"
    return "consistency" if key in LIVE_DATA_CONSISTENCY_TESTS else "contract"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    # A corrupt data file can break a fixture, so setup errors are routed too.
    if report.when not in {"setup", "call"} or not report.failed or item.get_closest_marker("live_data") is None:
        return
    routed = os.environ.get("LIVE_DATA_FAILURES_FILE")
    if routed:
        record = {
            "nodeid": item.nodeid,
            "surfaces": sorted(live_data_test_surfaces(item.nodeid) or ()),
            "kind": live_data_test_kind(item.nodeid),
        }
        with open(routed, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")


@pytest.fixture
def failing_git_pushes(tmp_path_factory, monkeypatch):
    """Arm the next ``count`` ``git push`` calls to fail like GitHub's commit_refs 5xx.

    A fake ``git`` on PATH intercepts every caller, so a push site that bypasses
    ``github_write`` fails instead of silently passing.
    """
    import shutil

    from vllm import github_write

    monkeypatch.setattr(github_write, "PUSH_RETRY_DELAYS", (0, 0, 0))
    bin_dir = tmp_path_factory.mktemp("fake-git")
    log, budget = bin_dir / "pushes", bin_dir / "failures"
    budget.write_text("0")
    (bin_dir / "git").write_text(f"""#!/bin/sh
skip=; sub=
for arg do
  if [ -n "$skip" ]; then skip=; continue; fi
  case "$arg" in -C|-c) skip=1 ;; -*) ;; *) sub=$arg; break ;; esac
done
if [ "$sub" = push ]; then
  echo push >> '{log}'
  if [ "$(wc -l < '{log}')" -le "$(cat '{budget}')" ]; then
    printf 'remote: fatal error in commit_refs\\n ! [remote rejected] HEAD -> x (failure)\\n' >&2
    exit 1
  fi
fi
exec '{shutil.which("git")}' "$@"
""")
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    def arm(count: int):
        log.write_text("")
        budget.write_text(str(count))
        return lambda: len(log.read_text().splitlines())

    return arm
