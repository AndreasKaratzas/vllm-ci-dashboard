"""Atomic data-surface ownership for last-known-good publication fallback.

The hourly collector produces many related files.  Restoring a single file
after a failed cross-view invariant can create a mixed-build snapshot, so each
entry below is an indivisible publication transaction.  Derived Operations v2
files are intentionally absent: they are rebuilt after source selection.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Iterable


PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION = 4
PRE_VIEW_RETIREMENT_SURFACE_CONTRACT_VERSION = 5
PRE_RUNTIME_PARITY_SURFACE_CONTRACT_VERSION = 6
PRE_PARITY_OVERRIDES_SURFACE_CONTRACT_VERSION = 7
PRE_TICKETING_RETIREMENT_SURFACE_CONTRACT_VERSION = 8
SURFACE_CONTRACT_VERSION = 9
RETIRED_SURFACES = frozenset({"ci_gating", "ci_changes", "ci_hotness"})
RETIRED_RUNTIME_PARITY_PATHS = frozenset({
    "data/vllm/ci/parity_report.json", "data/vllm/parity_report.json",
})
RETIRED_PARITY_OVERRIDE_PATHS = frozenset({"data/vllm/ci/parity_key_overrides.json"})
# Issue ticketing and owner routing left the dashboard; these were its inputs,
# outputs and ledgers.
RETIRED_TICKETING_PATHS = frozenset({
    "data/vllm/ci/ci_ownership.json",
    "data/vllm/ci/open_omni_surge_issues.json",
    "data/vllm/ci/open_queue_issues.json",
    "data/vllm/ci/open_queue_zombie_issues.json",
    "data/vllm/ci/ownership_config_parity.json",
})


@dataclass(frozen=True)
class SurfaceSpec:
    required_paths: tuple[str, ...]
    optional_paths: tuple[str, ...] = ()
    globs: tuple[str, ...] = ()


CI_CORE_WATCHER_STATE_PATHS = (
    "data/vllm/ci/open_amd_duration_regression_issues.json",
    "data/vllm/ci/open_amd_main_failure_issues.json",
    "data/vllm/ci/open_ci_area_regression_issues.json",
    "data/vllm/ci/open_ci_main_failure_issues.json",
)
AGENT_HEALTH_WATCHER_STATE_PATHS = (
    "data/vllm/ci/open_agent_health_issues.json",
)
INDEPENDENT_WATCHER_STATE_PATHS = frozenset(
    (*CI_CORE_WATCHER_STATE_PATHS, *AGENT_HEALTH_WATCHER_STATE_PATHS)
)


CI_CORE_SURFACE_SPEC = SurfaceSpec(
    required_paths=(
        "data/vllm/ci/amd_test_matrix.json",
        "data/vllm/ci/ci_health.json",
        "data/vllm/ci/config_parity.json",
        "data/vllm/ci/failure_trends.json",
        "data/vllm/ci/flaky_tests.json",
        "data/vllm/ci/ownership_config_parity.json",
        "data/vllm/ci/parity_report.json",
        "data/vllm/ci/shard_bases.json",
        "data/vllm/ci/test_group_parity.json",
        "data/vllm/parity_report.json",
        "data/vllm/test_results.json",
    ),
    optional_paths=(
        "data/vllm/ci/ci_ownership.json",
        "data/vllm/ci/parity_key_overrides.json",
        "data/vllm/ci/quarantine.json",
        "data/vllm/ci/shard_base_catalog.json",
        "data/vllm/ci/test_results/retention.json",
    ),
    globs=("data/vllm/ci/test_results/*.jsonl",),
)

CI_ANALYTICS_SURFACE_SPEC = SurfaceSpec(
    required_paths=("data/vllm/ci/analytics.json",),
)

CI_GATING_SURFACE_SPEC = SurfaceSpec(
    required_paths=(
        "data/vllm/ci/gating_nightlies.json",
        "data/vllm/ci/gating_proposals.json",
        "data/vllm/ci/gating_target_candidates.json",
        "data/vllm/ci/gating_targets.json",
    ),
)

# Schema-v1 and early schema-v2 publication state predate the analytics blast-
# radius split. Keep their exact ownership contract available so a currently
# degraded baseline can be validated in full before its proof is repartitioned.
PRE_ANALYTICS_CI_CORE_SURFACE_SPEC = SurfaceSpec(
    required_paths=(
        *CI_CORE_SURFACE_SPEC.required_paths,
        "data/vllm/ci/analytics.json",
        "data/vllm/ci/gating_nightlies.json",
    ),
    optional_paths=CI_CORE_SURFACE_SPEC.optional_paths,
    globs=CI_CORE_SURFACE_SPEC.globs,
)
PRE_ANALYTICS_CI_GATING_SURFACE_SPEC = SurfaceSpec(
    required_paths=tuple(
        path
        for path in CI_GATING_SURFACE_SPEC.required_paths
        if path != "data/vllm/ci/gating_nightlies.json"
    ),
)

CI_CHANGES_SURFACE_SPEC = SurfaceSpec(
    required_paths=("data/vllm/ci/group_changes.json",),
)

CI_HOTNESS_SURFACE_SPEC = SurfaceSpec(
    required_paths=("data/vllm/ci/hotness.json",),
)


# Live queue observations are produced independently every ten minutes and can
# be canonically republished without Buildkite access.  The three companion
# inputs below are produced by separate, slower collectors with independent
# failure modes.  Keeping those transactions separate prevents an old capacity
# or workload snapshot from rolling back a newer, already validated live queue
# generation.
QUEUE_LIVE_SURFACE_SPEC = SurfaceSpec(
    required_paths=(
        "data/vllm/ci/queue_jobs.json",
        "data/vllm/ci/queue_timeseries.jsonl",
    ),
    optional_paths=(
        "data/vllm/ci/open_queue_issues.json",
        "data/vllm/ci/open_queue_zombie_issues.json",
    ),
)
QUEUE_CAPACITY_SURFACE_SPEC = SurfaceSpec(
    required_paths=("data/vllm/ci/capacity_monitor.json",),
)
QUEUE_WORKLOAD_SURFACE_SPEC = SurfaceSpec(
    required_paths=("data/vllm/ci/workload_mapping.json",),
)
QUEUE_OMNI_SURFACE_SPEC = SurfaceSpec(
    required_paths=("data/vllm/ci/omni_surge_heuristic.json",),
    optional_paths=("data/vllm/ci/open_omni_surge_issues.json",),
)

# Contract v4 treated all four queue producer domains as one transaction.  A
# v4 fallback proof must be checked against this exact monolith before its
# hashes and clocks can be partitioned into the v5 child transactions.
PRE_QUEUE_SPLIT_SURFACE_SPEC = SurfaceSpec(
    required_paths=(
        *QUEUE_CAPACITY_SURFACE_SPEC.required_paths,
        *QUEUE_OMNI_SURFACE_SPEC.required_paths,
        *QUEUE_LIVE_SURFACE_SPEC.required_paths,
        *QUEUE_WORKLOAD_SURFACE_SPEC.required_paths,
    ),
    optional_paths=(
        *QUEUE_OMNI_SURFACE_SPEC.optional_paths,
        *QUEUE_LIVE_SURFACE_SPEC.optional_paths,
    ),
)


SURFACE_SPECS: dict[str, SurfaceSpec] = {
    "ci_core": CI_CORE_SURFACE_SPEC,
    "ci_analytics": CI_ANALYTICS_SURFACE_SPEC,
    "ci_gating": CI_GATING_SURFACE_SPEC,
    "ci_changes": CI_CHANGES_SURFACE_SPEC,
    "ci_hotness": CI_HOTNESS_SURFACE_SPEC,
    "queue": QUEUE_LIVE_SURFACE_SPEC,
    "queue_capacity": QUEUE_CAPACITY_SURFACE_SPEC,
    "queue_workload": QUEUE_WORKLOAD_SURFACE_SPEC,
    "queue_omni": QUEUE_OMNI_SURFACE_SPEC,
    "queue_lifecycle": SurfaceSpec(
        required_paths=("data/vllm/ci/queue_lifecycle.json",),
    ),
    "agent_health": SurfaceSpec(
        required_paths=("data/vllm/ci/agent_health.json",),
        globs=("data/vllm/ci/agent_health/*.jsonl",),
    ),
    "dns_health": SurfaceSpec(
        required_paths=("data/vllm/ci/dns_failures.json",),
    ),
    "docker_builds": SurfaceSpec(
        required_paths=("data/vllm/ci/docker_builds.json",),
    ),
    "github_home": SurfaceSpec(
        required_paths=(
            "data/vllm/ci/project_items.json",
            "data/vllm/issues.json",
            "data/vllm/prs.json",
            "data/vllm/releases.json",
        ),
    ),
    "perf_eval": SurfaceSpec(
        required_paths=(
            "data/vllm/perf_eval/events.jsonl",
            "data/vllm/perf_eval/perf_eval.json",
        ),
    ),
}
PRE_VIEW_RETIREMENT_SURFACE_SPECS = dict(SURFACE_SPECS)
SURFACE_SPECS = {
    name: spec for name, spec in SURFACE_SPECS.items() if name not in RETIRED_SURFACES
}
PRE_RUNTIME_PARITY_SURFACE_SPECS = dict(SURFACE_SPECS)
# Historical proof inventories retain both runtime parity files. Current
# source configuration parity remains a separate, supported benchmark.
CI_CORE_SURFACE_SPEC = SurfaceSpec(
    required_paths=tuple(path for path in CI_CORE_SURFACE_SPEC.required_paths
                         if path not in RETIRED_RUNTIME_PARITY_PATHS),
    optional_paths=CI_CORE_SURFACE_SPEC.optional_paths,
    globs=CI_CORE_SURFACE_SPEC.globs,
)
SURFACE_SPECS = {**SURFACE_SPECS, "ci_core": CI_CORE_SURFACE_SPEC}
PRE_PARITY_OVERRIDES_SURFACE_SPECS = dict(SURFACE_SPECS)
# Contract v7 still owned the optional runtime-parity override file. Validate
# that historical proof in full before publishing a supported-files-only v8.
CI_CORE_SURFACE_SPEC = SurfaceSpec(
    required_paths=CI_CORE_SURFACE_SPEC.required_paths,
    optional_paths=tuple(path for path in CI_CORE_SURFACE_SPEC.optional_paths
                         if path not in RETIRED_PARITY_OVERRIDE_PATHS),
    globs=CI_CORE_SURFACE_SPEC.globs,
)
SURFACE_SPECS = {**SURFACE_SPECS, "ci_core": CI_CORE_SURFACE_SPEC}
PRE_TICKETING_RETIREMENT_SURFACE_SPECS = dict(SURFACE_SPECS)
# Contract v8 still owned the ticketing files. Validate that historical proof
# in full before publishing a v9 without them.


def _without_ticketing(spec: SurfaceSpec) -> SurfaceSpec:
    return SurfaceSpec(
        required_paths=tuple(path for path in spec.required_paths
                             if path not in RETIRED_TICKETING_PATHS),
        optional_paths=tuple(path for path in spec.optional_paths
                             if path not in RETIRED_TICKETING_PATHS),
        globs=spec.globs,
    )


CI_CORE_SURFACE_SPEC = _without_ticketing(CI_CORE_SURFACE_SPEC)
QUEUE_LIVE_SURFACE_SPEC = _without_ticketing(QUEUE_LIVE_SURFACE_SPEC)
QUEUE_OMNI_SURFACE_SPEC = _without_ticketing(QUEUE_OMNI_SURFACE_SPEC)
SURFACE_SPECS = {
    **SURFACE_SPECS,
    "ci_core": CI_CORE_SURFACE_SPEC,
    "queue": QUEUE_LIVE_SURFACE_SPEC,
    "queue_omni": QUEUE_OMNI_SURFACE_SPEC,
}


# Schema-v1 publication state used one monolithic ``ci`` transaction.  Keep
# that contract out of the active ownership map while exposing enough metadata
# for state readers to partition and validate an already-committed manifest.
LEGACY_CI_SURFACE = "ci"
LEGACY_CI_SURFACE_SPEC = SurfaceSpec(
    required_paths=tuple(
        path
        for spec in (
            PRE_ANALYTICS_CI_CORE_SURFACE_SPEC,
            PRE_ANALYTICS_CI_GATING_SURFACE_SPEC,
            CI_CHANGES_SURFACE_SPEC,
            CI_HOTNESS_SURFACE_SPEC,
        )
        for path in spec.required_paths
    ),
    # Schema-v1 manifests predate the private watcher-state boundary. Keep
    # recognizing those entries during migration, but never restore them into
    # an active publication surface.
    optional_paths=(
        *PRE_ANALYTICS_CI_CORE_SURFACE_SPEC.optional_paths,
        *CI_CORE_WATCHER_STATE_PATHS,
    ),
    globs=PRE_ANALYTICS_CI_CORE_SURFACE_SPEC.globs,
)
LEGACY_SURFACE_SPECS = {LEGACY_CI_SURFACE: LEGACY_CI_SURFACE_SPEC}
LEGACY_SURFACE_ALIASES = {
    LEGACY_CI_SURFACE: frozenset(
        {"ci_core", "ci_analytics", "ci_gating", "ci_changes", "ci_hotness"}
    ),
}


def ignored_watcher_state_paths(surface: str) -> frozenset[str]:
    """Return historical private-ledger entries accepted for one surface.

    These files are independently mutable automation state, not dashboard
    publication bytes. The allowlist is deliberately surface-specific so an
    unrelated or misplaced manifest entry still fails closed.
    """
    if surface in {LEGACY_CI_SURFACE, "ci_core"}:
        return frozenset(CI_CORE_WATCHER_STATE_PATHS)
    if surface == "agent_health":
        return frozenset(AGENT_HEALTH_WATCHER_STATE_PATHS)
    return frozenset()


# These are invalidation edges, not ordinary data-flow dependencies: if a
# source surface falls back, each listed dependent must fall back too.
# Private analytics and core health can recover independently. Retired producer
# domains exist only in the historical restore-proof inventory.
FALLBACK_DEPENDENCIES: dict[str, frozenset[str]] = {}


def fallback_dependency_closure(surfaces: Iterable[str]) -> frozenset[str]:
    """Return the transitive active-surface fallback closure.

    Unknown inputs and dangling dependency edges fail closed instead of being
    silently omitted from an atomic restore.
    """
    requested = (surfaces,) if isinstance(surfaces, str) else surfaces
    closure = {str(surface).strip() for surface in requested if str(surface).strip()}
    unknown = closure - set(SURFACE_SPECS)
    if unknown:
        raise ValueError(f"unknown publication surfaces: {sorted(unknown)}")

    pending = list(closure)
    while pending:
        surface = pending.pop()
        dependents = set(FALLBACK_DEPENDENCIES.get(surface, ()))
        dangling = dependents - set(SURFACE_SPECS)
        if dangling:
            raise ValueError(
                f"fallback dependencies for {surface} reference unknown surfaces: "
                f"{sorted(dangling)}"
            )
        for dependent in dependents - closure:
            closure.add(dependent)
            pending.append(dependent)
    return frozenset(closure)


# Static/publication-contract files that are deliberately not eligible for a
# data fallback.  A defect in one of these remains a global hard failure.
# The visitor-count snapshot keeps its own last value instead of falling back.
GLOBAL_DATA_PATHS = frozenset({
    "data/site/projects.json",
    "data/vllm/ci/operations_v2.json",
    "data/vllm/ci/operations_v2.json.gz",
    "data/vllm/ci/operations_v2_manifest.json",
    "data/vllm/ci/publication_state.json",
    "data/vllm/ci/view_count.json",
})


SOURCE_SURFACES = {
    "analytics": "ci_analytics",
    "agent_health": "agent_health",
    # The logical AMD test-health signal is primarily the ci_core-owned parsed
    # test-result ledger; analytics contributes only supplementary metadata.
    "amd_test_signal": "ci_core",
    "ci_health": "ci_core",
    "config_parity": "ci_core",
    "test_group_parity": "ci_core",
    "amd_test_matrix": "ci_core",
    "capacity_monitor": "queue_capacity",
    "queue_timeseries": "queue",
    "queue_jobs": "queue",
    "workload_mapping": "queue_workload",
    "omni_heuristic": "queue_omni",
    "project_items": "github_home",
}

# Operations is a derived read model, so its findings must roll back the source
# transactions that can actually produce each invariant. Keep this exhaustive:
# silently defaulting a new code to ci_core can leave the bad source current and
# turn a recoverable data problem into a blocked deployment.
_OPS_GLOBAL = frozenset()
_OPS_ANALYTICS = frozenset({"ci_analytics"})
_OPS_CORE = frozenset({"ci_core"})
_OPS_QUEUE = frozenset({"queue"})
_OPS_QUEUE_CHILDREN = frozenset({
    "queue",
    "queue_capacity",
    "queue_omni",
    "queue_workload",
})
_OPS_AGENT_HEALTH = frozenset({"agent_health"})
_OPS_ANALYTICS_CORE = frozenset({"ci_analytics", "ci_core"})
_OPS_ANALYTICS_CORE_QUEUE = frozenset({"ci_analytics", "ci_core"}) | (
    _OPS_QUEUE_CHILDREN
)
_OPS_ORG_SUMMARY_PRODUCERS = frozenset({
    "ci_analytics",
    "ci_core",
    "queue",
    "queue_capacity",
    "queue_lifecycle",
})
_OPS_RETIRED_QUEUE_PRODUCERS = frozenset({
    "agent_health",
    "ci_analytics",
    "ci_core",
}) | _OPS_QUEUE_CHILDREN

CONTEXTUAL_OPERATIONS_FINDING_CODES = frozenset({
    "operations-source-from-future",
    "operations-source-provenance",
    "operations-source-timestamp",
    "operations-stale-source",
    "operations-stale-source-fallback",
})

OPERATIONS_FINDING_SURFACES: dict[str, frozenset[str]] = {
    # Ambiguous private inputs are a global publication-boundary failure, not
    # a defect that can be hidden by rolling back one source surface.
    "operations-source-ambiguous": _OPS_GLOBAL,
    # Agent-health section.
    "operations-agent-health-accounting": _OPS_AGENT_HEALTH,
    "operations-agent-health-cofail-default": _OPS_AGENT_HEALTH,
    "operations-agent-health-failing-state": _OPS_AGENT_HEALTH,
    "operations-agent-health-infra-flag": _OPS_AGENT_HEALTH,
    "operations-agent-health-main-scope": _OPS_AGENT_HEALTH,
    "operations-agent-health-missing": _OPS_AGENT_HEALTH,
    "operations-agent-health-options": _OPS_AGENT_HEALTH,
    "operations-agent-health-pipeline-scope": _OPS_AGENT_HEALTH,
    "operations-agent-health-queue-scope": _OPS_AGENT_HEALTH,
    "operations-agent-health-rollup-shape": _OPS_AGENT_HEALTH,
    "operations-agent-health-started-coverage": _OPS_AGENT_HEALTH,
    # AMD test-health rows: membership comes from core test results; the
    # state-bearing variants also consume analytics job state.
    "operations-amd-build-count": _OPS_CORE,
    "operations-amd-build-job-variant-alias": _OPS_CORE,
    "operations-amd-build-job-variant-state-alias": _OPS_ANALYTICS_CORE,
    "operations-amd-build-state-count": _OPS_ANALYTICS_CORE,
    "operations-amd-historical-reliability": _OPS_ANALYTICS,
    "operations-amd-latest-build-count": _OPS_ANALYTICS_CORE,
    "operations-amd-latest-catalog-count": _OPS_CORE,
    "operations-amd-latest-job-variant-alias": _OPS_CORE,
    "operations-amd-latest-job-variant-state-alias": _OPS_ANALYTICS_CORE,
    "operations-amd-latest-state-count": _OPS_ANALYTICS_CORE,
    "operations-amd-logical-group-build-mismatch": _OPS_CORE,
    "operations-amd-logical-group-counts": _OPS_CORE,
    "operations-amd-logical-group-job-build": _OPS_CORE,
    "operations-amd-logical-group-nightly-counts": _OPS_ANALYTICS_CORE,
    "operations-amd-logical-group-nightly-missing": _OPS_ANALYTICS_CORE,
    "operations-amd-logical-group-percentage": _OPS_CORE,
    "operations-amd-logical-group-shape": _OPS_CORE,
    "operations-amd-logical-group-source": _OPS_CORE,
    "operations-amd-logical-group-unavailable-build": _OPS_CORE,
    "operations-amd-logical-groups-exceed-job-variants": _OPS_CORE,
    "operations-amd-retained-count": _OPS_CORE,
    "operations-amd-retained-job-variant-alias": _OPS_CORE,
    # Gating combines reviewed configuration, queue capacity, and selected
    # core/analytics evidence depending on the exact projection.
    # Private analytics and normalized reliability projections.
    "operations-flaky-candidate-source": _OPS_ANALYTICS,
    "operations-current-latency-projection": _OPS_ANALYTICS,
    "operations-current-parity-projection": _OPS_CORE,
    "operations-bundle-retired-sections": _OPS_GLOBAL,
    "operations-retired-view": _OPS_GLOBAL,
    "operations-main-ci-cohort": _OPS_ANALYTICS,
    "operations-reliability-cohort": _OPS_ANALYTICS,
    "operations-reliability-cohort-build-numbers": _OPS_ANALYTICS,
    "operations-reliability-cohort-composition": _OPS_ANALYTICS,
    "operations-reliability-cohort-source": _OPS_ANALYTICS,
    "operations-reliability-denominator": _OPS_ANALYTICS,
    "operations-reliability-denominator-sum": _OPS_ANALYTICS,
    "operations-reliability-evidence-count": _OPS_ANALYTICS,
    "operations-reliability-evidence-ref": _OPS_ANALYTICS,
    "operations-reliability-evidence-type": _OPS_ANALYTICS,
    "operations-reliability-group-identity": _OPS_ANALYTICS,
    "operations-reliability-group-source": _OPS_ANALYTICS,
    "operations-reliability-hardware-identity": _OPS_ANALYTICS,
    "operations-reliability-max-duration": _OPS_ANALYTICS,
    "operations-reliability-missing-links": _OPS_ANALYTICS,
    "operations-reliability-observation-source": _OPS_ANALYTICS,
    "operations-reliability-source-pipeline": _OPS_ANALYTICS,
    "operations-reliability-unavailable": _OPS_ANALYTICS,
    "operations-retry-attempt-count": _OPS_ANALYTICS,
    "operations-retry-links": _OPS_ANALYTICS,
    "operations-retry-recovery-count": _OPS_ANALYTICS,
    "operations-retry-source": _OPS_ANALYTICS,
    "operations-comparison-payload-budget": _OPS_ANALYTICS,
    # Nightly history combines analytics history with current core health.
    "operations-latest-nightly": _OPS_ANALYTICS_CORE,
    "operations-latest-nightly-ahead": _OPS_CORE,
    "operations-nightly-retention": _OPS_ANALYTICS_CORE,
    # Queue-only projections and one legacy whole-bundle sentinel.
    "operations-queue-history": _OPS_QUEUE,
    "operations-queue-payload-budget": _OPS_QUEUE,
    "operations-retired-mi355b": _OPS_RETIRED_QUEUE_PRODUCERS,
    # Size guards are data-dependent across the compact shell producers.
    "operations-health-payload-budget": _OPS_ANALYTICS_CORE_QUEUE,
    "operations-home-payload-budget": _OPS_ANALYTICS_CORE_QUEUE,
    # These prove code/bundle contracts rather than one replaceable input.
    "operations-aggregate-provenance": _OPS_GLOBAL,
    "operations-bundle-freshness": _OPS_GLOBAL,
    "operations-bundle-json": _OPS_GLOBAL,
    "operations-bundle-org-summary-budget": _OPS_ORG_SUMMARY_PRODUCERS,
    "operations-bundle-org-summary-descriptor": _OPS_GLOBAL,
    "operations-bundle-org-summary-missing": _OPS_GLOBAL,
    "operations-bundle-org-summary-projection": _OPS_GLOBAL,
    "operations-bundle-org-summary-size": _OPS_GLOBAL,
    "operations-bundle-org-summary-source": frozenset({"queue_lifecycle"}),
    "operations-bundle-path": _OPS_GLOBAL,
    "operations-bundle-schema": _OPS_GLOBAL,
    "operations-bundle-sections": _OPS_GLOBAL,
    "operations-bundle-shape": _OPS_GLOBAL,
    "operations-bundle-size": _OPS_GLOBAL,
    "operations-schema": _OPS_GLOBAL,
    "operations-upstream-parity-scope": _OPS_GLOBAL,
}


# Audit codes that prove code, workflow, public-site, bundle, budget or
# publication-state contracts. No data restore can repair them, so they block
# publication even when their path happens to name a surface-owned file.
GLOBAL_FINDING_CODES = frozenset({
    "github-home-bundle-budget",
    "missing-active-frontend-asset",
    "missing-consumer",
    "missing-producer",
    "private-analytics-cache-ignore",
    "private-analytics-cache-publication",
    "private-analytics-lineage",
    "public-analytics-materialization",
    "public-analytics-projection",
    "public-manifest-invalid",
    "public-manifest-projection",
    "public-manifest-projections",
    "publication-fallback-expired",
    "publication-fallback-manifest-mismatch",
    "publication-state-blocked",
    "publication-state-invalid",
    "retired-frontend-asset",
    "workflow-cache-bust",
    "workflow-gh-pages-cancel",
    "workflow-gh-pages-concurrency",
    "workflow-hourly-step-missing",
    "workflow-hourly-step-order",
    "workflow-private-analytics-cache-boundary",
    "workflow-private-analytics-cache-feedback",
    "workflow-private-analytics-cache-key",
    "workflow-private-analytics-cache-order",
    "workflow-private-analytics-cache-restore",
    "workflow-private-analytics-cache-save",
    "workflow-private-analytics-cache-staging",
    "workflow-public-analytics-boundary",
    "workflow-public-analytics-feedback",
    "workflow-retired-producer",
    "workflow-stale-gh-pages-sync",
}) | frozenset(
    code for code, owners in OPERATIONS_FINDING_SURFACES.items() if not owners
)

# File-level parse, shape and retention codes. They belong to the surface that
# owns their path; an unowned path stays a global stop.
PATH_ROUTED_FINDING_CODES = frozenset({
    "ci-core-object",
    "ci-core-result-evidence",
    "ci-core-result-missing",
    "ci-core-runtime-commit",
    "data-shape",
    "empty-jsonl",
    "invalid-json",
    "invalid-jsonl-row",
    "missing-data-file",
    "missing-data-keys",
    "missing-json",
    "missing-jsonl",
    "publication-source-missing",
    "publication-source-shape",
    "public-file-budget",
    "storage-retention-invalid",
    "test-result-retention-invalid",
})
PATH_ROUTED_FINDING_CODE_PREFIXES = ("root-test-results-",)

# Byte bounds may roll a surface back to its last-known-good bytes, but an
# unavailable surface still publishes those bytes, so they never qualify.
NEVER_UNAVAILABLE_FINDING_CODES = frozenset({"storage-retention-invalid"})

_PREFIX_ROUTES = (
    (("ci-health-", "matrix-", "parity-matrix-", "definition-parity-", "shard-"), "ci_core"),
    (("analytics-",), "ci_analytics"),
    (("current-parity-", "current-mirror-", "current-runtime-", "root-test-results-current-"), "ci_core"),
    (("latency-",), "ci_analytics"),
    (("queue-lifecycle-",), "queue_lifecycle"),
    (("dns-health-",), "dns_health"),
    (("docker-builds-",), "docker_builds"),
    (("queue-",), "queue"),
    (("ci-pr-", "linked-ci-pr-", "rocm-pr-", "ci-custom-tag", "rocm-custom-tag", "home-", "project-issue-"), "github_home"),
)


def finding_code_route(code: str) -> str | None:
    """Classify how ``finding_surfaces`` attributes a finding code.

    - ``global``: never attributed; the finding always blocks.
    - ``path``: the surface that owns the finding's path; an unowned or
      missing path blocks.
    - ``context``: an owned path, else the surface of ``context["source"]``.
    - ``code``: an owned path, else the code's own surface table.
    - ``None``: unknown, so the finding blocks whatever its path.
    """
    if code in GLOBAL_FINDING_CODES:
        return "global"
    if code in PATH_ROUTED_FINDING_CODES or code.startswith(PATH_ROUTED_FINDING_CODE_PREFIXES):
        return "path"
    if code in CONTEXTUAL_OPERATIONS_FINDING_CODES or code.startswith("operations-source-"):
        return "context"
    if code in OPERATIONS_FINDING_SURFACES or _prefix_owner(code):
        return "code"
    return None


def _prefix_owner(code: str) -> str | None:
    for prefixes, owner in _PREFIX_ROUTES:
        if code.startswith(prefixes):
            return owner
    return None


# Manifest ``shell.sources`` keys whose producer is one publication surface.
MANIFEST_SOURCE_SURFACES = {
    **SOURCE_SURFACES,
    "main_ci": "ci_analytics",
    "perf_eval": "perf_eval",
}
UNAVAILABLE_SOURCE_REASON = "publication_surface_unavailable"

# Warning codes that publish their surface as pending: not yet collected, but
# progressing within its bound, so it neither degrades nor blocks.
DOCKER_BUILDS_PENDING_CODE = "docker-builds-bootstrap-pending"
PENDING_FINDING_CODES = frozenset({DOCKER_BUILDS_PENDING_CODE})

# Public names of publication surfaces, for publication_status and the
# manifest's unavailable rows. "ci" names the schema-v1 monolithic surface.
PUBLICATION_SURFACE_LABELS = {
    "agent_health": "Agent health",
    "ci": "CI health",
    "ci_analytics": "CI analytics",
    "ci_core": "CI core health",
    "dns_health": "DNS health",
    "docker_builds": "Docker builds",
    "github_home": "Project activity",
    "perf_eval": "Performance evaluation",
    "queue": "Queue health",
    "queue_capacity": "Queue capacity",
    "queue_lifecycle": "Queue lifecycle",
    "queue_omni": "Omni queue surge",
    "queue_workload": "Queue workload mapping",
}


def declared_unavailable_codes(state: Any) -> dict[str, frozenset[str]]:
    """Return each surface a selector state publishes as unavailable, with its audit codes.

    An unavailable surface keeps its hash-attested last-known-good bytes, so it
    must also be a fallback surface. Only the declared codes may be accepted on
    it. Malformed declarations raise ValueError.
    """
    if not isinstance(state, dict) or "unavailable_surfaces" not in state:
        return {}
    raw = state.get("unavailable_surfaces")
    fallback = state.get("fallback_surfaces")
    since = state.get("unavailable_since")
    reasons = state.get("unavailable_reasons")
    if (
        not isinstance(raw, list)
        or not raw
        or not all(isinstance(surface, str) and surface in SURFACE_SPECS for surface in raw)
        or raw != sorted(set(raw))
        or not isinstance(fallback, list)
        or not set(raw) <= set(fallback)
        or not isinstance(since, dict)
        or set(since) != set(raw)
        or not isinstance(reasons, dict)
        or set(reasons) != set(raw)
        or not all(_valid_unavailable_reason(reasons[surface]) for surface in raw)
    ):
        raise ValueError("publication state declares invalid unavailable surfaces")
    return {surface: frozenset(reasons[surface]["codes"]) for surface in raw}


def _valid_unavailable_reason(reason: Any) -> bool:
    codes = reason.get("codes") if isinstance(reason, dict) else None
    return (
        isinstance(reason, dict)
        and isinstance(reason.get("reason"), str)
        and bool(reason["reason"])
        and isinstance(codes, list)
        and bool(codes)
        and all(isinstance(code, str) and code for code in codes)
        and codes == sorted(set(codes))
    )


def declared_unavailable_surfaces(state: Any) -> frozenset[str]:
    """Return the surfaces a selector state publishes as unavailable."""
    return frozenset(declared_unavailable_codes(state))


def _matches(path: str, pattern: str) -> bool:
    return PurePosixPath(path).match(pattern)


def surface_for_path(path: str) -> str | None:
    """Return the unique owning surface for a repository-relative path."""
    normalized = PurePosixPath(str(path or "")).as_posix()
    owners = []
    for name, spec in SURFACE_SPECS.items():
        if normalized in {*spec.required_paths, *spec.optional_paths} or any(
            _matches(normalized, pattern) for pattern in spec.globs
        ):
            owners.append(name)
    if len(owners) > 1:
        raise ValueError(f"publication path {normalized!r} has multiple owners: {owners}")
    return owners[0] if owners else None


def finding_surfaces(finding: Any) -> frozenset[str]:
    """Route an audit finding to source transactions, or return a hard stop.

    Dispatches on ``finding_code_route``. An empty result means the finding is
    global, unknown or unowned and must not be hidden by restoring data. Paths
    under code/config/docs always win over a coincidentally similar code prefix.
    """
    path = str(getattr(finding, "path", "") or "")
    code = str(getattr(finding, "code", "") or "")
    context = getattr(finding, "context", {}) or {}

    route = finding_code_route(code)
    if route is None or route == "global":
        return frozenset()
    if path:
        owner = surface_for_path(path)
        if owner:
            return frozenset({owner})
        if path.startswith(("docs/", ".github/", "scripts/", "config/")):
            return frozenset()
        if path.startswith("data/") and path not in GLOBAL_DATA_PATHS:
            # Unknown data has no safe atomic rollback contract.
            return frozenset()
    if route == "path":
        return frozenset()
    if route == "context":
        owner = SOURCE_SURFACES.get(str(context.get("source") or ""))
        return frozenset({owner}) if owner else frozenset()
    if code in OPERATIONS_FINDING_SURFACES:
        return OPERATIONS_FINDING_SURFACES[code]
    owner = _prefix_owner(code)
    return frozenset({owner}) if owner else frozenset()


def unavailable_finding_surfaces(finding: Any) -> frozenset[str]:
    """Return the surfaces a finding may mark unavailable, or none if it must block."""
    code = str(getattr(finding, "code", "") or "")
    if code in NEVER_UNAVAILABLE_FINDING_CODES or code.endswith("-budget"):
        return frozenset()
    return finding_surfaces(finding)


def public_manifest_ownership_path(relative: str) -> str:
    """Translate a path relative to data/ into the repository namespace."""
    return f"data/{PurePosixPath(relative).as_posix()}"
