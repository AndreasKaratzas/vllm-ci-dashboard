#!/usr/bin/env python3
# cspell:ignore AKIA ASIA baprs bkua bxox gaierror github_pat pousr xapp xoxb
"""Audit the dashboard's generated data, frontend contracts, and deploy path.

The normal pytest suite has focused unit and schema checks. This script is the
cross-surface pass: it follows the user-facing dashboard numbers back to their
JSON files, verifies that related views agree on the same source of truth, and
checks the workflows that publish those files.

Usage:
    python scripts/vllm/audit_dashboard_data.py
    python scripts/vllm/audit_dashboard_data.py --format json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vllm.ci.dns_failures import (  # noqa: E402
    LEGACY_PUBLIC_OUTPUT_MAX_BYTES as DNS_FAILURES_LEGACY_MAX_BYTES,
    PUBLIC_OUTPUT_MAX_BYTES as DNS_FAILURES_MAX_BYTES,
    PUBLIC_OUTPUT_TOP_LEVEL_KEYS as DNS_PUBLIC_OUTPUT_TOP_LEVEL_KEYS,
    PUBLICATION_RETENTION_COUNT_KEYS as DNS_PUBLICATION_RETENTION_COUNT_KEYS,
    PUBLICATION_RETENTION_KEYS as DNS_PUBLICATION_RETENTION_KEYS,
    PUBLICATION_RETENTION_POLICY as DNS_PUBLICATION_RETENTION_POLICY,
    SCANNED_JOB_STATES as DNS_SCANNED_JOB_STATES,
)
from vllm.ci.docker_builds import (  # noqa: E402
    MAX_FRESH_AGE_HOURS as DOCKER_BUILDS_MAX_FRESH_AGE_HOURS,
    PUBLIC_OUTPUT_MAX_BYTES as DOCKER_BUILDS_MAX_BYTES,
    PUBLIC_PATH as DOCKER_BUILDS_DATA_PATH,
    validate_public as validate_docker_builds,
)
from vllm import docker_builds_bootstrap  # noqa: E402
from vllm.publication_surfaces import (  # noqa: E402
    LEGACY_CI_SURFACE,
    LEGACY_CI_SURFACE_SPEC,
    LEGACY_SURFACE_ALIASES,
    PRE_ANALYTICS_CI_CORE_SURFACE_SPEC,
    PRE_ANALYTICS_CI_GATING_SURFACE_SPEC,
    PRE_PARITY_OVERRIDES_SURFACE_CONTRACT_VERSION,
    PRE_PARITY_OVERRIDES_SURFACE_SPECS,
    PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION,
    PRE_QUEUE_SPLIT_SURFACE_SPEC,
    PRE_RUNTIME_PARITY_SURFACE_CONTRACT_VERSION,
    PRE_RUNTIME_PARITY_SURFACE_SPECS,
    PRE_TICKETING_RETIREMENT_SURFACE_CONTRACT_VERSION,
    PRE_TICKETING_RETIREMENT_SURFACE_SPECS,
    PRE_VIEW_RETIREMENT_SURFACE_CONTRACT_VERSION,
    PRE_VIEW_RETIREMENT_SURFACE_SPECS,
    RETIRED_SURFACES,
    GLOBAL_FINDING_CODES,
    INCONCLUSIVE_EXIT_CODE,
    INCONCLUSIVE_FINDING_CODES,
    SOURCE_SURFACES,
    SURFACE_CONTRACT_VERSION,
    SURFACE_SPECS,
    SurfaceSpec,
    UNAVAILABLE_SOURCE_REASON,
    declared_unavailable_codes,
    fallback_dependency_closure,
    finding_owners,
    ignored_watcher_state_paths,
    published_tolerated_findings,
    tolerable_finding,
    tolerated_finding_identity,
    unavailable_finding_surfaces,
)
from vllm.dashboard_storage_budget import group_max_bytes, writer_max_bytes  # noqa: E402
from vllm.amd_queue_registry import TARGET_HARDWARE  # noqa: E402
from vllm.constants import (  # noqa: E402
    AGENT_HEALTH_ATTRIBUTIONS,
    AGENT_HEALTH_NODE_SUSPECT,
    amd_gpu_hardware,
)

ROOT = Path(__file__).resolve().parent.parent.parent
AMD_QUEUE_REGISTRY_STALE_HOURS = 48
DATA = ROOT / "data"
VLLM = DATA / "vllm"
CI = VLLM / "ci"

AMD_FAILURE_STATES = {"failed", "timed_out", "broken", "soft_fail"}
AMD_WAITING_STATES = {"running", "scheduled", "assigned"}
OPERATIONS_SOURCE_MAX_AGE_HOURS = 6
OPERATIONS_FRESH_SOURCE_KEYS = frozenset({
    "analytics",
    "agent_health",
    "amd_test_signal",
    "ci_health",
    "config_parity",
    "test_group_parity",
    "amd_test_matrix",
    "capacity_monitor",
    "queue_timeseries",
    "queue_jobs",
    "workload_mapping",
    "omni_heuristic",
    "project_items",
})
OPERATIONS_SOURCE_MAX_AGE_OVERRIDES = {
    # AMD results may remain unchanged across failed or artifact-free nightlies.
    # Bound their verified collection observation, retaining the result clock.
    "amd_test_signal": 36,
    # Project #39 is refreshed with the hourly GitHub Home collection.
    "project_items": 36,
}
PUBLICATION_FALLBACK_MAX_AGE_HOURS = 36
# A dense lifecycle reconciliation is explicitly resumable across at most 16
# 100-request attempts. Because 50-minute workflow runs are serialized, that
# bound can take 13h20 after the first due attempt. Add the normal two-hour
# cadence lead and two hours of scheduler/runner headroom, then round up.
QUEUE_LIFECYCLE_MAX_AGE_HOURS = 18
QUEUE_LIFECYCLE_SCOPE_MISMATCH_MAX_HOURS = 6
QUEUE_LIVE_SURFACE = "queue"
QUEUE_COMPANION_SURFACES = frozenset({
    "queue_capacity",
    "queue_omni",
    "queue_workload",
})
QUEUE_SPLIT_SURFACES = frozenset({
    QUEUE_LIVE_SURFACE,
    *QUEUE_COMPANION_SURFACES,
})
FULL_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
SHARD_EVIDENCE_REQUIRED_KEYS = frozenset({
    "pipeline",
    "build_number",
    "build_commit",
    "build_state",
    "roster_complete",
    "result_file",
    "job_names",
})
SHARD_TERMINAL_BUILD_STATES = frozenset({
    "passed",
    "failed",
    "timed_out",
    "canceled",
    "broken",
    "blocked",
})
# A build in these states has final AMD evidence only when the collector
# proves every AMD job settled (``amd_complete``); only non-AMD jobs still run.
AMD_COMPLETE_RUNNING_BUILD_STATES = frozenset({"running", "failing", "canceling"})
SHARD_RESULT_FILE_RE = re.compile(r"\d{4}-\d{2}-\d{2}_amd\.jsonl")
PUBLIC_FILE_WARN_BYTES = 64 * 1024 * 1024
PUBLIC_FILE_HARD_BYTES = 85 * 1024 * 1024
PUBLIC_SITE_WARN_BYTES = 250 * 1024 * 1024
DNS_FAILURES_DATA_PATH = "data/vllm/ci/dns_failures.json"
OPERATIONS_RAW_DATA_PATH = "data/vllm/ci/operations_v2.json"
OPERATIONS_GZIP_DATA_PATH = "data/vllm/ci/operations_v2.json.gz"
DNS_EVIDENCE_MAX_ITEMS = 5000
DNS_MAX_FRESH_AGE_HOURS = 12
DNS_OUTCOME_CONTRACT = "dns-job-outcomes-v1"
# Publications labelled with the retired all-states scope are accepted only
# when generated before this cutover.
DNS_ALL_STATES_SCOPE_RETIRED_AT = datetime(2026, 11, 17, tzinfo=timezone.utc)
AMD_MATRIX_RETENTION_POLICY = "incident_first_connected_logical_cohorts_v2"
AMD_MATRIX_DETAIL_CONTRACT = "source_aggregates_with_connected_published_detail_v1"
AMD_MATRIX_MAX_BYTES = writer_max_bytes("amd_test_matrix")
DNS_WINDOW_OPTIONS = (
    ("1h", "Last hour", 1),
    ("3h", "Last 3 hours", 3),
    ("12h", "Last 12 hours", 12),
    ("24h", "Last day", 24),
    ("72h", "Last 3 days", 72),
    ("168h", "Last 7 days", 168),
    ("720h", "Last 30 days", 720),
)
DNS_TARGET_CATEGORIES = (
    "huggingface_hub",
    "vllm_public_assets",
    "aws_s3",
    "github",
    "pypi",
    "other_public",
    "unknown",
)
DNS_SIGNATURE_IDS = frozenset({
    "temporary_name_resolution",
    "name_or_service_unknown",
    "urllib3_name_resolution",
    "curl_could_not_resolve",
    "getaddrinfo_eai_again",
    "getaddrinfo_failed",
    "no_such_host",
    "nodename_not_known",
    "temporary_failure_resolving",
    "dns_resolution_failed",
})
DNS_COVERAGE_STATUSES = frozenset({"not_collected", "partial", "complete"})
DNS_TIME_BASES = frozenset({"log_timestamp", "job_finished_at"})
DNS_JOB_STATES = frozenset({"passed", "soft", "hard"})
DNS_OUTCOME_COUNT_FIELDS = (
    "passed_jobs",
    "soft_failed_jobs",
    "hard_failed_jobs",
)
DNS_OUTCOME_COUNT_FIELD_BY_STATE = {
    "passed": "passed_jobs",
    "soft": "soft_failed_jobs",
    "hard": "hard_failed_jobs",
}
DNS_PIPELINES = ("ci",)
DNS_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
)
DNS_UTC_SECOND_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
DNS_SAFE_COORD_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
DNS_ARBITRARY_HOST_RE = re.compile(
    r"\b(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,63}\b",
    re.IGNORECASE,
)
DNS_SECRET_OR_URL_RE = re.compile(
    r"(?:\b(?:xox[a-z]|xapp)-[A-Za-z0-9-]{12,}|"
    r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})|"
    r"\bbk[a-z]{1,6}_[A-Za-z0-9]{16,}|\bhf_[A-Za-z0-9]{16,}|"
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|"
    r"\bauthorization\s*[:=]|"
    r"\b(?:bearer|basic)\s+[A-Za-z0-9+/_.~=-]{12,}|"
    r"-----BEGIN(?: [A-Z0-9]+)* PRIVATE KEY(?: BLOCK)?-----|"
    r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|"
    r"password|secret|token)\b[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9+/_.~=-]{8,}|"
    r"(?:https?|s3)://|git@)",
    re.IGNORECASE,
)
DNS_RAW_LOG_RE = re.compile(
    r"(?:"
    r"temporary failure in name resolution|name or service not known|could not resolve host|"
    r"nameresolutionerror|getaddrinfo|socket\.gaierror|traceback|\\[nr])",
    re.IGNORECASE,
)
PRIVATE_ANALYTICS_PATH = "vllm/ci/analytics.json"
PRIVATE_ANALYTICS_DATA_PATH = f"data/{PRIVATE_ANALYTICS_PATH}"
PUBLIC_ANALYTICS_PROJECTOR_ID = "public_analytics_v1"
PRIVATE_ANALYTICS_CACHE_VERSION = "analytics-builds-v1"
PRIVATE_ANALYTICS_CACHE_PATH = (
    f"data/vllm/ci/.cache/{PRIVATE_ANALYTICS_CACHE_VERSION}"
)
PRIVATE_ANALYTICS_CACHE_MANIFEST_PATH = PRIVATE_ANALYTICS_CACHE_PATH.removeprefix(
    "data/"
)
PRIVATE_ANALYTICS_CACHE_SAMPLE = (
    f"{PRIVATE_ANALYTICS_CACHE_MANIFEST_PATH}/ci.json"
)
PRIVATE_ANALYTICS_CACHE_BOUNDARY_MARKER = "PRIVATE-ANALYTICS-CACHE-BOUNDARY"
PUBLICATION_STATE_RELATIVE = Path("data/vllm/ci/publication_state.json")
# Rules that compare two upstream-derived views, or an upstream topology with
# an expectation of it. Upstream changes break them without the data being
# unsafe, so they publish fresh data flagged as degraded instead of failing.
CROSS_VIEW_CONSISTENCY_CODES = frozenset({
    "analytics-all-main-cohort-composition",
    "analytics-retired-queue",
    "definition-parity-identity-family-count",
    "definition-parity-identity-family-coverage",
    "matrix-health-hardware-count",
    "operations-amd-latest-catalog-count",
    "operations-amd-logical-group-nightly-counts",
    "operations-amd-logical-group-nightly-missing",
    "operations-main-ci-cohort",
    "operations-nightly-retention",
    "operations-reliability-cohort-composition",
    "operations-retired-mi355b",
    "queue-lifecycle-families",
    "queue-lifecycle-queue-map",
    "queue-retired-mi355b",
    "shard-config-evidence-mismatch",
})
# Data checks in run order, with the surfaces a crash in each is charged to.
# A check that spans surfaces is charged to none, which falls every surface back.
DATA_CHECKS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("audit_publication_surface_files", ()),
    ("audit_data_inventory", ()),
    ("audit_publication_size", ()),
    ("audit_bounded_publication_retention", ()),
    ("audit_github_home_bundle", ("github_home",)),
    ("audit_operations_v2", ()),
    ("audit_operations_bundle", ()),
    ("audit_home_pr_issue_data", ("github_home",)),
    ("audit_ci_health", ("ci_core",)),
    ("audit_root_test_results", ("ci_core",)),
    ("audit_test_result_retention", ("ci_core",)),
    ("audit_shard_bases", ("ci_core",)),
    ("audit_analytics", ("ci_analytics",)),
    ("audit_amd_matrix", ("ci_core",)),
    ("audit_queue_data", ("queue",)),
    ("audit_queue_lifecycle", ("queue_lifecycle",)),
    ("audit_dns_failures", ("dns_health",)),
    ("audit_docker_builds", ("docker_builds",)),
)
DECLARED_PUBLICATION_SURFACE_NAMES = frozenset(SURFACE_SPECS)
PUBLICATION_SURFACE_REQUIRED_KEYS = {
    "data/vllm/ci/shard_base_catalog.json": {
        "schema_version",
        "source",
        "normalization_bases",
        "pipelines",
        "definitions",
        "evidence",
    },
    "data/vllm/ci/failure_trends.json": {
        "generated_at",
        "new_failures",
        "recently_fixed",
        "top_offenders",
        "pass_rate_trend",
        "mttf",
        "degrading_modules",
    },
    "data/vllm/ci/flaky_tests.json": {
        "generated_at",
        "tests",
        "total_flaky",
        "window_builds",
    },
    "data/vllm/releases.json": {"collected_at", "releases"},
}


def _reject_nonfinite_json_constant(value: str) -> None:
    """Reject Python's non-standard NaN/Infinity JSON extensions."""
    raise ValueError(f"non-finite JSON number: {value}")


def _uses_declared_publication_domain() -> bool:
    """Avoid applying production aliases to monkeypatched test-local specs."""
    return set(SURFACE_SPECS) == DECLARED_PUBLICATION_SURFACE_NAMES


def _publication_legacy_aliases() -> dict[str, frozenset[str]]:
    if not _uses_declared_publication_domain():
        return {}
    return LEGACY_SURFACE_ALIASES


def _historical_publication_specs() -> dict[str, SurfaceSpec]:
    return PRE_VIEW_RETIREMENT_SURFACE_SPECS if _uses_declared_publication_domain() else SURFACE_SPECS


def _publication_fallback_closure(surfaces: set[str]) -> set[str]:
    if not _uses_declared_publication_domain():
        return set(surfaces)
    retired = surfaces & set(RETIRED_SURFACES)
    return set(fallback_dependency_closure(surfaces - retired)) | retired


def _pre_queue_split_surface_names() -> set[str]:
    """Return the exact active surface-name domain used by contract v4."""
    return set(_historical_publication_specs()) - set(QUEUE_COMPANION_SURFACES)


def _pre_queue_split_spec(surface: str) -> SurfaceSpec:
    """Resolve one v4 surface without trusting the narrower v5 queue spec."""
    if surface == QUEUE_LIVE_SURFACE:
        return PRE_QUEUE_SPLIT_SURFACE_SPEC
    return _historical_publication_specs()[surface]


def _publication_spec_owns_path(spec: SurfaceSpec, relative: str) -> bool:
    return relative in {*spec.required_paths, *spec.optional_paths} or any(
        Path(relative).match(pattern) for pattern in spec.globs
    )


def _publication_expected_paths(root: Path, spec: SurfaceSpec) -> set[str]:
    expected = set(spec.required_paths)
    expected.update(
        relative
        for relative in spec.optional_paths
        if (root / relative).is_file()
    )
    expected.update(
        candidate.relative_to(root).as_posix()
        for pattern in spec.globs
        for candidate in root.glob(pattern)
        if candidate.is_file()
    )
    return expected


def _publication_head_descriptor(
    root: Path,
    relative: str,
) -> dict[str, object] | None:
    """Describe a path only when the worktree still matches committed HEAD."""
    try:
        committed = subprocess.run(
            ["git", "show", f"HEAD:{relative}"],
            cwd=root,
            check=True,
            capture_output=True,
        ).stdout
        current = (root / relative).read_bytes()
    except (OSError, subprocess.CalledProcessError):
        return None
    if current != committed:
        return None
    return {
        "bytes": len(committed),
        "sha256": hashlib.sha256(committed).hexdigest(),
    }


def _migrated_publication_manifest_entries(
    surface: str,
    entries: object,
) -> object:
    if not isinstance(entries, dict):
        return entries
    ignored = ignored_watcher_state_paths(surface)
    return {
        relative: descriptor
        for relative, descriptor in entries.items()
        if relative not in ignored
    }


def _migrated_publication_restored_paths(
    surface: str,
    paths: object,
) -> object:
    if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
        return paths
    ignored = ignored_watcher_state_paths(surface)
    return sorted(path for path in paths if path not in ignored)


def _publication_surface_expansions(
    surfaces: list[str],
    aliases: dict[str, frozenset[str]],
) -> dict[str, frozenset[str]]:
    expansions: dict[str, frozenset[str]] = {}
    expanded: set[str] = set()
    for surface in surfaces:
        targets = aliases.get(surface, frozenset({surface}))
        if not targets or not set(targets) <= set(_historical_publication_specs()):
            raise ValueError(f"publication surface {surface!r} cannot be migrated")
        if expanded & set(targets):
            raise ValueError("publication surface aliases overlap active surfaces")
        expansions[surface] = targets
        expanded.update(targets)
    return expansions


def _partition_publication_manifest(
    root: Path,
    manifest: dict[str, dict],
    expansions: dict[str, frozenset[str]],
) -> dict[str, dict]:
    partitioned: dict[str, dict] = {}
    for surface, targets in expansions.items():
        entries = _migrated_publication_manifest_entries(
            surface, manifest[surface]
        )
        if not isinstance(entries, dict):
            raise ValueError("publication fallback manifest entries must be objects")
        if targets == frozenset({surface}):
            partitioned[surface] = dict(entries)
            continue
        child_entries = {target: {} for target in targets}
        for relative, descriptor in entries.items():
            owners = [
                target
                for target in targets
                if _publication_spec_owns_path(_historical_publication_specs()[target], relative)
            ]
            if len(owners) != 1:
                raise ValueError(
                    "legacy fallback manifest path lacks one active owner"
                )
            child_entries[owners[0]][relative] = descriptor
        for target, entries_for_target in child_entries.items():
            if set(entries_for_target) != _publication_expected_paths(
                root, _historical_publication_specs()[target]
            ):
                raise ValueError(
                    f"legacy fallback manifest partition for {target} is incomplete"
                )
            partitioned[target] = entries_for_target
    return partitioned


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list:
    return value if isinstance(value, list) else []


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_nonnegative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _ci_analytics_test_signal_build(analytics: dict, health: dict, side: str) -> dict:
    """Bind analytics to that GPU role's explicit current CI test signal."""
    builds = _rows(_mapping(analytics.get("ci")).get("builds"))
    section = _mapping(health.get(side))
    signal = _mapping(section.get("latest_test_signal_build") or section.get("latest_build"))
    number = signal.get("build_number") or signal.get("number")
    if signal.get("branch") == "main" and _buildkite_url_matches(signal.get("build_url") or signal.get("web_url"), "ci", number):
        matching = [row for row in builds if isinstance(row, dict) and row.get("number") == number]
        return matching[0] if len(matching) == 1 else {}
    # Explicit legacy/manual comparators retain their original head selection.
    return _mapping(builds[0]) if builds else {}


def _strict_positive_int_set(value: Any) -> set[int] | None:
    if not isinstance(value, list):
        return None
    if any(
        not isinstance(item, int) or isinstance(item, bool) or item <= 0
        for item in value
    ):
        return None
    return set(value)


def _buildkite_url_matches(
    value: Any,
    pipeline: str,
    build_number: Any = None,
    *,
    require_job: bool = False,
) -> bool:
    try:
        parsed = urlparse(str(value or ""))
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.netloc != "buildkite.com":
        return False
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 4 or parts[:3] != ["vllm", pipeline, "builds"]:
        return False
    actual = _safe_int(parts[3], -1)
    expected = _safe_int(build_number, -1) if build_number not in (None, "") else None
    if actual <= 0 or (expected is not None and actual != expected):
        return False
    suffix = parts[4:]
    if not require_job:
        return not suffix
    if len(suffix) < 2 or suffix[0] != "steps":
        return False
    if suffix[1] == "canvas":
        query = parse_qs(parsed.query)
        return bool(query.get("jid") or query.get("sid"))
    return bool(suffix[1])


@dataclass(frozen=True)
class DataSpec:
    relpath: str
    producers: tuple[str, ...]
    consumers: tuple[str, ...]
    required_keys: tuple[str, ...] = ()
    description: str = ""


DATA_SPECS: tuple[DataSpec, ...] = (
    DataSpec(
        "data/site/projects.json",
        ("scripts/render.py",),
        ("config/public_data_manifest.json",),
        ("projects",),
        "Project selector/config shell",
    ),
    DataSpec(
        "data/vllm/prs.json",
        ("scripts/collect.py",),
        ("docs/assets/js/ops-v2.js",),
        ("collected_at", "prs"),
        "Home PR list and top PR counters",
    ),
    DataSpec(
        "data/vllm/issues.json",
        ("scripts/collect.py",),
        ("docs/assets/js/ops-v2.js",),
        ("collected_at", "issues"),
        "Home project #39 issue list and issue counter",
    ),
    DataSpec(
        "data/vllm/test_results.json",
        ("scripts/collect_ci.py",),
        ("config/public_data_manifest.json",),
        ("collected_at", "source", "rocm"),
        "Home test-result summary with assertion-based pass rates",
    ),
    DataSpec(
        "data/vllm/ci/ci_health.json",
        ("scripts/collect_ci.py", "scripts/vllm/ci/reporter.py"),
        ("docs/assets/js/utils.js", "scripts/vllm/build_operations_snapshot.py"),
        ("generated_at", "amd", "hardware_scope"),
        "CI Health cards and hardware test-count breakdown",
    ),
    DataSpec(
        "data/vllm/ci/config_parity.json",
        ("scripts/collect_ci.py",),
        ("scripts/vllm/build_operations_snapshot.py",),
        ("summary", "matches", "amd_only", "nvidia_only"),
        "Commit-pinned vLLM AMD/upstream CI source-definition parity",
    ),
    DataSpec(
        "data/vllm/ci/test_group_parity.json",
        (
            "scripts/collect_ci.py",
            "scripts/vllm/build_test_group_parity.py",
        ),
        ("scripts/vllm/build_operations_snapshot.py",),
        (
            "schema_version",
            "generated_at",
            "source",
            "scope",
            "summary",
            "rocm_inventory",
            "areas",
            "groups",
        ),
        "Immutable current-main CUDA logical groups and AMD route coverage",
    ),
    DataSpec(
        DNS_FAILURES_DATA_PATH,
        ("scripts/vllm/collect_dns_failures.py",),
        ("docs/assets/js/ops-v2.js",),
        (
            "schema_version",
            "generated_at",
            "retention",
            "default_window",
            "window_options",
            "count_basis",
            "scope",
            "classifier",
            "coverage",
            "windows",
            "evidence",
        ),
        "Observed DNS resolver signatures by AMD queue and physical node",
    ),
    DataSpec(
        DOCKER_BUILDS_DATA_PATH,
        ("scripts/vllm/collect_docker_builds.py",),
        ("web/src/data/sources.ts",),
        ("schema_version", "generated_at", "window", "coverage", "dims", "jobs"),
        "Observed ROCm docker build jobs on Buildkite main and PR builds",
    ),
    DataSpec(
        "data/vllm/ci/analytics.json",
        ("scripts/vllm/collect_analytics.py",),
        (
            "scripts/vllm/build_operations_snapshot.py",
            "scripts/vllm/amd_main_failure_watcher.py",
            "scripts/vllm/ci_main_failure_watcher.py",
        ),
        ("ci",),
        "Current main CI GPU cohorts and all-main reliability evidence",
    ),
    DataSpec(
        "data/vllm/ci/amd_test_matrix.json",
        ("scripts/vllm/collect_amd_test_matrix.py",),
        (
            "docs/assets/js/ops-v2.js",
            "scripts/vllm/build_operations_snapshot.py",
        ),
        (
            "generated_at",
            "source",
            "summary",
            "architectures",
            "best_hardware_policy",
            "health_groups",
            "rows",
        ),
        "AMD hardware matrix, best-hardware test-group health, and cross-view counts",
    ),
    DataSpec(
        "data/vllm/ci/queue_timeseries.jsonl",
        ("scripts/vllm/collect_queue_snapshot.py",),
        ("docs/assets/js/ops-v2.js", "scripts/vllm/build_operations_snapshot.py"),
        (),
        "Queue charts and wait/running workload trend",
    ),
    DataSpec(
        "data/vllm/ci/queue_jobs.json",
        ("scripts/vllm/collect_queue_snapshot.py",),
        ("scripts/vllm/build_operations_snapshot.py",),
        ("ts", "pending", "running"),
        "Queue job overlays and admin triage",
    ),
    DataSpec(
        "data/vllm/ci/queue_lifecycle.json",
        ("scripts/vllm/collect_queue_lifecycle.py",),
        (
            "scripts/vllm/build_operations_snapshot.py",
            "docs/assets/js/ops-v2.js",
        ),
        (
            "schema_version",
            "generated_at",
            "window",
            "scope",
            "totals",
            "queues",
            "hourly",
            "coverage",
            "provenance",
        ),
        "Direct observed event-time lifecycle metrics for the ci-infra-routed MI250/MI300/MI355 queues",
    ),
    DataSpec(
        "data/vllm/ci/workload_mapping.json",
        ("scripts/vllm/collect_workload_mapping.py",),
        ("scripts/vllm/build_operations_snapshot.py",),
        (
            "schema_version",
            "generated_at",
            "collection_start",
            "coverage",
            "repositories",
            "window",
            "scope",
            "semantics",
            "totals",
            "hourly",
            "daily",
        ),
        "Hourly and daily Omni CI versus main vLLM mappings onto monitored AMD queues",
    ),
    DataSpec(
        "data/vllm/ci/operations_v2.json",
        ("scripts/vllm/build_operations_snapshot.py",),
        ("docs/assets/js/ops-v2.js",),
        (
            "schema_version", "generated_at", "nightly", "reliability",
            "queue", "amd_agent_health",
        ),
        "Versioned AMD current-signal and upstream reliability read model",
    ),
    DataSpec(
        "data/vllm/ci/operations_v2_manifest.json",
        ("scripts/vllm/build_operations_snapshot.py",),
        ("docs/assets/js/ops-v2.js",),
        (
            "schema_version",
            "bundle_version",
            "generated_at",
            "shell",
            "organization_summary",
            "sections",
        ),
        "Fast operational shell and lazy evidence-section manifest",
    ),
    DataSpec(
        "data/vllm/ci/org_summary.json",
        ("scripts/vllm/build_operations_snapshot.py",),
        ("README.md",),
        (
            "schema_id",
            "schema_version",
            "generated_at",
            "project",
            "test_groups",
            "test_group_parity",
            "health_checks",
            "queues",
            "definitions",
            "sources",
        ),
        "Stable compact CI contract for organization-wide OSS rollups",
    ),
    DataSpec(
        "data/vllm/ci/project_items.json",
        ("scripts/collect.py",),
        ("scripts/collect.py",),
        ("generated_at", "items_by_number", "project", "project_url"),
        "Read-only GitHub Projects status and issue-state evidence",
    ),
    DataSpec(
        "data/vllm/ci/omni_surge_heuristic.json",
        ("scripts/vllm/omni_surge_watcher.py",),
        ("scripts/vllm/build_operations_snapshot.py",),
        ("generated_at", "source_status", "total_groups", "trigger", "healthy"),
        "Omni queue threshold derived from every current pipeline definition",
    ),
    DataSpec(
        "data/vllm/perf_eval/perf_eval.json",
        ("scripts/vllm/collect_perf_eval.py",),
        ("docs/assets/js/ops-v2.js",),
        ("generated_at", "pipeline", "metric_meta", "models", "summary"),
        "Webhook-fed AMD performance and accuracy series",
    ),
)


@dataclass
class Finding:
    severity: str
    code: str
    message: str
    path: str = ""
    context: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out = {"severity": self.severity, "code": self.code, "message": self.message}
        if self.path:
            out["path"] = self.path
        if self.context:
            out["context"] = self.context
        return out


@dataclass
class AuditReport:
    findings: list[Finding] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def degradations(self) -> list[Finding]:
        """Fresh, publishable defects that still require operator attention."""
        return [f for f in self.findings if f.severity == "degradation"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warning"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "errors": [f.as_dict() for f in self.errors],
            "degradations": [f.as_dict() for f in self.degradations],
            "warnings": [f.as_dict() for f in self.warnings],
            "metrics": self.metrics,
        }


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def result_count(row: dict[str, Any]) -> int:
    match = re.search(r"\((\d+)\)\s*$", str(row.get("name") or ""))
    return int(match.group(1)) if match else 1


def normalize_job_name(name: str) -> str:
    text = re.sub(r"^(mi\d+_\d+|gpu_\d+|amd_\w+):\s*", "", name or "", flags=re.I)
    return re.sub(r"\s+", " ", text).strip()


def is_amd_queue(name: str) -> bool:
    return str(name or "").startswith("amd_") or str(name or "") == "amd-cpu"


def is_mi_hardware(name: Any) -> bool:
    from vllm.constants import amd_gpu_hardware

    normalized = str(name or "").strip().casefold()
    return bool(amd_gpu_hardware(normalized if normalized.startswith("amd_") else "amd_" + normalized))


def is_retired_queue(name: str) -> bool:
    normalized = str(name or "").strip().casefold()
    return "mi355b" in normalized


def is_mi355b_queue(name: str) -> bool:
    return "mi355b" in str(name or "").casefold()


def same_repo(ref_repo: str | None, default_repo: str) -> bool:
    return (ref_repo or default_repo).lower() == default_repo.lower()


class DashboardAudit:
    def __init__(
        self,
        root: Path = ROOT,
        *,
        allow_publication_fallback: bool = True,
        publication_state_path: Path | None = None,
    ):
        self.root = root
        self.report = AuditReport()
        self._json_cache: dict[Path, Any] = {}
        self._operations_snapshot_path_cache: Path | None = None
        self._operations_snapshot_path_resolved = False
        self.allow_publication_fallback = allow_publication_fallback
        self.publication_state_path = (
            publication_state_path
            if publication_state_path is not None
            else self.root / PUBLICATION_STATE_RELATIVE
        )
        self._fallback_surfaces_cache: frozenset[str] | None = None
        self._unavailable_codes: dict[str, frozenset[str]] = {}

    def run(self) -> AuditReport:
        """Audit the generated data; one crashing check fails only its surfaces."""
        try:
            self.fallback_surfaces()
        except Exception as exc:
            self._fallback_surfaces_cache = frozenset()
            self._unavailable_codes = {}
            self.error(
                "publication-state-invalid",
                f"publication state cannot be read: {type(exc).__name__}",
                self.rel(self.publication_state_path),
            )
        for name, surfaces in DATA_CHECKS:
            if name == "audit_queue_data":
                self.check(name, surfaces, validate_derived=True, require_current_scope=True)
            else:
                self.check(name, surfaces)
        self.accept_unavailable_surfaces()
        return self.report

    def check(self, name: str, surfaces: tuple[str, ...], **kwargs: Any) -> None:
        """Run one audit method, turning an exception into a finding on its surfaces."""
        try:
            getattr(self, name)(**kwargs)
        except Exception as exc:
            self.error(
                "audit-check-crashed",
                f"{name} raised {type(exc).__name__}: {str(exc)[:300]}",
                context={"check": name, "surfaces": list(surfaces)},
            )

    def run_code_contract(self) -> AuditReport:
        """Audit code, workflow and config contracts that no data run can change."""
        self.audit_data_lineage()
        self.audit_frontend_contracts()
        self.audit_workflows()
        return self.report

    def unavailable_surfaces(self) -> frozenset[str]:
        """Attested fallback surfaces that the selector published as unavailable."""
        self.fallback_surfaces()
        return frozenset(self._unavailable_codes)

    def accept_unavailable_surfaces(self) -> None:
        """Downgrade errors owned only by attested unavailable surfaces.

        Those surfaces failed in both the candidate and last-known-good data
        and are published as explicitly unavailable, so the defects declared
        for them are degradations. An undeclared code on such a surface, and
        every unattributed, never-publishable or byte-budget finding, still fails.
        """
        self.fallback_surfaces()
        declared = self._unavailable_codes
        if not declared:
            return
        for finding in self.report.findings:
            if finding.severity != "error":
                continue
            surfaces = unavailable_finding_surfaces(finding)
            if surfaces and all(
                finding.code in declared.get(surface, frozenset())
                for surface in surfaces
            ):
                finding.severity = "degradation"
                finding.context = {
                    **finding.context,
                    "unavailable_surfaces": sorted(surfaces),
                }

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root))
        except ValueError:
            return str(path)

    def audit_bounded_publication_retention(self) -> None:
        """Validate optional writer-emitted omission accounting recursively."""
        locations = {
            "data/site/projects.json": ("publication_retention",),
            "data/vllm/prs.json": ("publication_retention",),
            "data/vllm/issues.json": ("publication_retention",),
            "data/vllm/releases.json": ("publication_retention",),
            "data/vllm/ci/project_items.json": ("publication_retention",),
            "data/vllm/ci/workload_mapping.json": ("retention", "publication"),
            "data/vllm/ci/ci_health.json": ("publication_retention",),
            "data/vllm/ci/config_parity.json": ("publication_retention",),
            "data/vllm/ci/test_group_parity.json": ("publication_retention",),
            "data/vllm/ci/failure_trends.json": ("publication_retention",),
            "data/vllm/ci/flaky_tests.json": ("publication_retention",),
            "data/vllm/ci/amd_test_matrix.json": ("publication_retention",),
            "data/vllm/ci/queue_jobs.json": ("publication_retention",),
            "data/vllm/ci/shard_base_catalog.json": ("publication_retention",),
            "data/vllm/ci/publication_state.json": ("publication_retention",),
            "data/vllm/ci/omni_surge_heuristic.json": ("publication_retention",),
            "data/vllm/ci/quarantine.json": ("publication_retention",),
        }

        def account_rows(value: object, prefix: str = "") -> list[tuple[str, dict]]:
            rows: list[tuple[str, dict]] = []
            if not isinstance(value, dict):
                return rows
            if {"source", "published", "omitted"}.issubset(value):
                rows.append((prefix or "retention", value))
            for key, child in value.items():
                if isinstance(child, dict):
                    rows.extend(account_rows(child, f"{prefix}.{key}".strip(".")))
            return rows

        for relpath, keys in locations.items():
            payload = self.load_json(relpath, {})
            if not isinstance(payload, dict):
                continue
            block: object = payload
            for key in keys:
                block = block.get(key) if isinstance(block, dict) else None
            # Compatibility: old last-known-good generations predate the bound.
            # Every new writer generation emits this block and is audited here.
            if block is None:
                continue
            if not isinstance(block, dict):
                self.error(
                    "storage-retention-invalid",
                    "publication retention metadata must be an object",
                    relpath,
                )
                continue
            max_bytes = block.get("max_bytes")
            if (
                isinstance(max_bytes, bool)
                or not isinstance(max_bytes, int)
                or max_bytes <= 0
            ):
                self.error(
                    "storage-retention-invalid",
                    "publication retention max_bytes must be a positive integer",
                    relpath,
                )
            else:
                source_path = self.root / relpath
                if source_path.exists() and source_path.stat().st_size > max_bytes:
                    self.error(
                        "storage-retention-invalid",
                        f"published file exceeds its attested {max_bytes}-byte bound",
                        relpath,
                    )
            rows = account_rows(block)
            if not rows:
                self.error(
                    "storage-retention-invalid",
                    "publication retention has no source/published/omitted accounting",
                    relpath,
                )
            for label, row in rows:
                source = row.get("source")
                published = row.get("published")
                omitted = row.get("omitted")
                valid_counts = all(
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and value >= 0
                    for value in (source, published, omitted)
                )
                complete = row.get("complete")
                if not valid_counts or source != published + omitted:
                    self.error(
                        "storage-retention-invalid",
                        f"{label} retention counts do not reconcile",
                        relpath,
                    )
                if complete is not None and (
                    not isinstance(complete, bool) or complete != (omitted == 0)
                ):
                    self.error(
                        "storage-retention-invalid",
                        f"{label} completeness does not match omitted rows",
                        relpath,
                    )
            complete = block.get("complete_relative_to_source")
            if complete is not None and not isinstance(complete, bool):
                self.error(
                    "storage-retention-invalid",
                    "complete_relative_to_source must be boolean",
                    relpath,
                )
            elif isinstance(complete, bool) and rows:
                all_complete = all(row.get("omitted") == 0 for _label, row in rows)
                if complete != all_complete:
                    self.error(
                        "storage-retention-invalid",
                        "top-level completeness does not match omitted rows",
                        relpath,
                    )

    def audit_github_home_bundle(self) -> None:
        """Enforce the aggregate Home allocation independently of git staging."""
        relpaths = (
            "data/site/projects.json",
            "data/vllm/prs.json",
            "data/vllm/issues.json",
            "data/vllm/releases.json",
            "data/vllm/ci/project_items.json",
        )
        existing = [self.root / relpath for relpath in relpaths]
        total_bytes = sum(path.stat().st_size for path in existing if path.exists())
        max_bytes = group_max_bytes("github_home")
        if total_bytes > max_bytes:
            self.error(
                "github-home-bundle-budget",
                f"GitHub Home bundle is {total_bytes} bytes; budget is {max_bytes}",
                "data/vllm",
            )
        self.report.metrics["github_home_bundle"] = {
            "bytes": total_bytes,
            "max_bytes": max_bytes,
        }

    def add(
        self,
        severity: str,
        code: str,
        message: str,
        path: str | Path = "",
        *,
        context: dict[str, Any] | None = None,
    ) -> None:
        self.report.findings.append(
            Finding(severity, code, message, str(path), context or {})
        )

    def error(
        self,
        code: str,
        message: str,
        path: str | Path = "",
        *,
        context: dict[str, Any] | None = None,
    ) -> None:
        severity = "degradation" if code in CROSS_VIEW_CONSISTENCY_CODES else "error"
        self.add(severity, code, message, path, context=context)

    def warning(
        self,
        code: str,
        message: str,
        path: str | Path = "",
        *,
        context: dict[str, Any] | None = None,
    ) -> None:
        self.add("warning", code, message, path, context=context)

    def degradation(
        self,
        code: str,
        message: str,
        path: str | Path = "",
        *,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Record a fresh, publishable defect without making the audit fail."""
        self.add("degradation", code, message, path, context=context)

    def report_cross_surface_build_mismatch(
        self,
        code: str,
        message: str,
        path: str | Path,
        *,
        left_surface: str,
        left_build: object,
        right_surface: str,
        right_build: object,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Allow only build skew proven by one directionally older LKG surface.

        A split publication can intentionally combine a validated older surface
        with a newer current surface.  The restore manifest is verified by
        ``fallback_surfaces`` before this exception is considered.  Both-current,
        both-restored, non-monotonic, and unparseable mismatches remain errors.
        """
        left_number = _safe_int(left_build, -1)
        right_number = _safe_int(right_build, -1)
        fallback = self.fallback_surfaces()
        left_restored = left_surface in fallback
        right_restored = right_surface in fallback
        expected_skew = (
            left_number > 0
            and right_number > 0
            and left_restored != right_restored
            and (
                (left_restored and left_number < right_number)
                or (right_restored and right_number < left_number)
            )
        )
        if not expected_skew:
            self.error(code, message, path, context=context)
            return

        fallback_surface = left_surface if left_restored else right_surface
        fallback_build = left_number if left_restored else right_number
        current_surface = right_surface if left_restored else left_surface
        current_build = right_number if left_restored else left_number
        self.warning(
            f"{code}-fallback-skew",
            (
                f"{message}; accepted because publication state attests "
                f"{fallback_surface} build #{fallback_build} as last-known-good "
                f"while {current_surface} advanced to build #{current_build}"
            ),
            path,
            context={
                **(context or {}),
                "fallback_surface": fallback_surface,
                "fallback_build_number": fallback_build,
                "current_surface": current_surface,
                "current_build_number": current_build,
            },
        )

    def fallback_surfaces(self) -> frozenset[str]:
        if self._fallback_surfaces_cache is not None:
            return self._fallback_surfaces_cache
        if not self.allow_publication_fallback:
            self._fallback_surfaces_cache = frozenset()
            return self._fallback_surfaces_cache
        path = self.publication_state_path
        if not path.exists():
            self._fallback_surfaces_cache = frozenset()
            return self._fallback_surfaces_cache
        try:
            state = json.loads(
                path.read_text(),
                parse_constant=_reject_nonfinite_json_constant,
            )
        except (OSError, ValueError) as exc:
            self.error(
                "publication-state-invalid",
                f"publication fallback state is unreadable: {exc}",
                self.rel(path),
            )
            self._fallback_surfaces_cache = frozenset()
            return self._fallback_surfaces_cache
        if not isinstance(state, dict):
            self.error(
                "publication-state-invalid",
                "publication state must be a JSON object",
                self.rel(path),
            )
            self._fallback_surfaces_cache = frozenset()
            return self._fallback_surfaces_cache

        def reject(message: str, *, code: str = "publication-state-invalid"):
            self.error(code, message, self.rel(path))
            self._fallback_surfaces_cache = frozenset()
            return self._fallback_surfaces_cache

        def valid_surface_list(value: object, allowed: set[str]) -> bool:
            return (
                isinstance(value, list)
                and all(isinstance(surface, str) for surface in value)
                and all(surface in allowed for surface in value)
                and len(set(value)) == len(value)
            )

        def verify_manifest(
            surface: str,
            spec: SurfaceSpec,
            entries: object,
        ) -> bool:
            entries = _migrated_publication_manifest_entries(surface, entries)
            expected_paths = (
                _publication_expected_paths(self.root, spec)
                - ignored_watcher_state_paths(surface)
            )
            if not isinstance(entries, dict) or set(entries) != expected_paths:
                self.error(
                    "publication-fallback-manifest-mismatch",
                    f"{surface} restored path set no longer matches publication state",
                    self.rel(path),
                    context={"surface": surface},
                )
                return False
            valid = True
            for relative, descriptor in entries.items():
                target = self.root / relative
                expected_size = (
                    descriptor.get("bytes") if isinstance(descriptor, dict) else None
                )
                expected_sha = (
                    descriptor.get("sha256")
                    if isinstance(descriptor, dict)
                    else None
                )
                if (
                    not target.is_file()
                    or not isinstance(expected_size, int)
                    or not re.fullmatch(r"[0-9a-f]{64}", str(expected_sha or ""))
                    or target.stat().st_size != expected_size
                    or hashlib.sha256(target.read_bytes()).hexdigest() != expected_sha
                ):
                    self.error(
                        "publication-fallback-manifest-mismatch",
                        f"{surface} restored content changed at {relative}",
                        self.rel(path),
                        context={"surface": surface, "path": relative},
                    )
                    valid = False
            return valid

        def verify_restored_paths(
            surface: str,
            entries: object,
            restored: object,
        ) -> bool:
            if not isinstance(entries, dict):
                return False
            migrated = _migrated_publication_restored_paths(surface, restored)
            if migrated == sorted(entries):
                return True
            self.error(
                "publication-fallback-manifest-mismatch",
                f"{surface} restored path list no longer matches publication state",
                self.rel(path),
                context={"surface": surface},
            )
            return False

        schema_version = state.get("schema_version")
        mode = state.get("mode")
        if (
            schema_version not in {1, 2}
            or not re.fullmatch(r"[0-9a-f]{40}", str(state.get("baseline_ref") or ""))
            or _parse_timestamp(state.get("generated_at")) is None
            or state.get("fallback_max_age_hours") != PUBLICATION_FALLBACK_MAX_AGE_HOURS
        ):
            return reject(
                "publication state has an invalid schema or common metadata"
            )

        degraded_raw = state.get("degraded_surfaces")
        degraded_since = state.get("degraded_since")
        declared_unavailable: dict[str, frozenset[str]] = {}
        manifest = state.get("restored_manifest")
        restored_paths = state.get("restored_paths")

        if schema_version == 1:
            aliases = _publication_legacy_aliases()
            allowed_v1 = set(_historical_publication_specs()) | set(aliases)
            if (
                mode not in {"current", "fallback", "blocked"}
                or not valid_surface_list(degraded_raw, allowed_v1)
            ):
                return reject(
                    "schema-v1 publication state has an invalid mode or surface list",
                )
            if mode == "blocked":
                return reject(
                    "publication selector state is blocked",
                    code="publication-state-blocked",
                )
            if mode == "current":
                if (
                    degraded_raw
                    or degraded_since not in ({}, None)
                    or manifest not in ({}, None)
                    or restored_paths not in ({}, None)
                ):
                    return reject(
                        "current publication state cannot declare degraded or "
                        "restored surfaces"
                    )
                self._fallback_surfaces_cache = frozenset()
                return self._fallback_surfaces_cache
            if (
                not degraded_raw
                or not isinstance(degraded_since, dict)
                or set(degraded_since) != set(degraded_raw)
                or any(
                    _parse_timestamp(value) is None
                    for value in degraded_since.values()
                )
                or not isinstance(manifest, dict)
                or set(manifest) != set(degraded_raw)
                or (
                    restored_paths is not None
                    and (
                        not isinstance(restored_paths, dict)
                        or set(restored_paths) != set(degraded_raw)
                    )
                )
            ):
                return reject(
                    "publication state lacks complete degradation or fallback "
                    "attestations"
                )

            # Verify the committed schema-v1 transaction as one monolith
            # before translating its proof and clock to active child surfaces.
            raw_valid = True
            for surface in degraded_raw:
                spec = (
                    LEGACY_CI_SURFACE_SPEC
                    if surface == LEGACY_CI_SURFACE and surface in aliases
                    else _historical_publication_specs()[surface]
                )
                migrated_entries = _migrated_publication_manifest_entries(
                    surface, manifest[surface]
                )
                raw_valid = verify_manifest(
                    surface, spec, manifest[surface]
                ) and raw_valid
                if restored_paths is not None:
                    raw_valid = verify_restored_paths(
                        surface,
                        migrated_entries,
                        restored_paths.get(surface),
                    ) and raw_valid
            if not raw_valid:
                self._fallback_surfaces_cache = frozenset()
                return self._fallback_surfaces_cache
            try:
                expansions = _publication_surface_expansions(degraded_raw, aliases)
                partitioned_manifest = _partition_publication_manifest(
                    self.root, manifest, expansions
                )
            except ValueError as exc:
                return reject(str(exc))
            fallback_surfaces = {
                target for targets in expansions.values() for target in targets
            }
            if _publication_fallback_closure(fallback_surfaces) != fallback_surfaces:
                return reject(
                    "schema-v1 fallback omits a required dependent surface"
                )
            fallback_since = {
                target: degraded_since[surface]
                for surface, targets in expansions.items()
                for target in targets
            }
            manifest = partitioned_manifest
        else:
            fresh_raw = state.get("fresh_degraded_surfaces")
            fallback_raw = state.get("fallback_surfaces")
            fallback_since = state.get("fallback_since")
            surface_contract_version = state.get("surface_contract_version")
            if (
                _uses_declared_publication_domain()
                and surface_contract_version is not None
                and type(surface_contract_version) is not int
            ):
                return reject(
                    "schema-v2 publication state uses an invalid surface contract"
                )
            if (
                _uses_declared_publication_domain()
                and surface_contract_version
                not in (
                    None,
                    PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION,
                    PRE_VIEW_RETIREMENT_SURFACE_CONTRACT_VERSION,
                    PRE_RUNTIME_PARITY_SURFACE_CONTRACT_VERSION,
                    PRE_PARITY_OVERRIDES_SURFACE_CONTRACT_VERSION,
                    PRE_TICKETING_RETIREMENT_SURFACE_CONTRACT_VERSION,
                    SURFACE_CONTRACT_VERSION,
                )
            ):
                return reject(
                    "schema-v2 publication state uses an unsupported surface "
                    "contract"
                )
            pre_queue_split_contract = (
                _uses_declared_publication_domain()
                and surface_contract_version
                == PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION
            )
            historical_surface_contract = (
                _uses_declared_publication_domain()
                and surface_contract_version
                in (None, PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION)
            )
            allowed_v2 = (
                _pre_queue_split_surface_names()
                if historical_surface_contract
                else set(_historical_publication_specs())
                if surface_contract_version == PRE_VIEW_RETIREMENT_SURFACE_CONTRACT_VERSION
                else set(SURFACE_SPECS)
            )
            proof_specs = (
                PRE_RUNTIME_PARITY_SURFACE_SPECS
                if _uses_declared_publication_domain() and surface_contract_version == PRE_RUNTIME_PARITY_SURFACE_CONTRACT_VERSION
                else PRE_PARITY_OVERRIDES_SURFACE_SPECS
                if _uses_declared_publication_domain() and surface_contract_version == PRE_PARITY_OVERRIDES_SURFACE_CONTRACT_VERSION
                else PRE_TICKETING_RETIREMENT_SURFACE_SPECS
                if _uses_declared_publication_domain() and surface_contract_version == PRE_TICKETING_RETIREMENT_SURFACE_CONTRACT_VERSION
                else SURFACE_SPECS
                if _uses_declared_publication_domain() and surface_contract_version == SURFACE_CONTRACT_VERSION
                else _historical_publication_specs()
            )
            if (
                mode not in {"current", "degraded", "fallback", "mixed", "blocked"}
                or not valid_surface_list(degraded_raw, allowed_v2)
                or not valid_surface_list(fresh_raw, allowed_v2)
                or not valid_surface_list(fallback_raw, allowed_v2)
            ):
                return reject(
                    "schema-v2 publication state has an invalid mode or surface list",
                )

            degraded_set = set(degraded_raw)
            fresh_set = set(fresh_raw)
            fallback_set = set(fallback_raw)
            try:
                declared_unavailable = declared_unavailable_codes(state)
            except ValueError as exc:
                return reject(str(exc))
            mode_sets_are_valid = {
                "current": not fresh_set and not fallback_set,
                "degraded": bool(fresh_set) and not fallback_set,
                "fallback": not fresh_set and bool(fallback_set),
                "mixed": bool(fresh_set) and bool(fallback_set),
                # A blocked selector may have stopped before producing complete
                # timing or manifest attestations, but its surface union must
                # still be internally consistent.
                "blocked": True,
            }
            if (
                fresh_set & fallback_set
                or degraded_set != fresh_set | fallback_set
                or not mode_sets_are_valid[mode]
            ):
                return reject(
                    "schema-v2 degraded surfaces do not match their selection modes",
                )
            if mode == "blocked":
                return reject(
                    "publication selector state is blocked",
                    code="publication-state-blocked",
                )
            if (
                mode == "current"
                and (
                    degraded_set
                    or degraded_since not in ({}, None)
                    or fallback_since not in ({}, None)
                    or manifest not in ({}, None)
                    or restored_paths not in ({}, None)
                )
            ):
                return reject(
                    "current publication state cannot declare degraded or restored "
                    "surfaces"
                )
            if (
                not isinstance(degraded_since, dict)
                or set(degraded_since) != degraded_set
                or any(
                    _parse_timestamp(value) is None
                    for value in degraded_since.values()
                )
                or not isinstance(fallback_since, dict)
                or set(fallback_since) != fallback_set
                or any(
                    _parse_timestamp(value) is None
                    for value in fallback_since.values()
                )
                or (
                    fallback_set
                    and (not isinstance(manifest, dict) or set(manifest) != fallback_set)
                )
                or (not fallback_set and manifest not in ({}, None))
                or (
                    fallback_set
                    and restored_paths is not None
                    and (
                        not isinstance(restored_paths, dict)
                        or set(restored_paths) != fallback_set
                    )
                )
                or (not fallback_set and restored_paths not in ({}, None))
            ):
                return reject(
                    "publication state lacks complete degradation or fallback "
                    "attestations"
                )
            pre_analytics_contract = (
                _uses_declared_publication_domain()
                and surface_contract_version is None
                and bool({"ci_core", "ci_gating"} & degraded_set)
            )
            if pre_analytics_contract and fallback_set:
                if "ci_core" in fallback_set and "ci_gating" not in fallback_set:
                    return reject(
                        "pre-analytics ci_core fallback omits its legacy gating dependent"
                    )

                # Verify every byte against the exact pre-split ownership
                # contract before repartitioning its proof.
                verified_entries: dict[str, dict] = {}
                raw_valid = True
                for surface in sorted(fallback_set):
                    if surface == "ci_core":
                        spec = PRE_ANALYTICS_CI_CORE_SURFACE_SPEC
                    elif surface == "ci_gating":
                        spec = PRE_ANALYTICS_CI_GATING_SURFACE_SPEC
                    else:
                        spec = _pre_queue_split_spec(surface)
                    entries = _migrated_publication_manifest_entries(
                        surface, manifest[surface]
                    )
                    raw_valid = verify_manifest(
                        surface, spec, manifest[surface]
                    ) and raw_valid
                    if restored_paths is not None:
                        raw_valid = verify_restored_paths(
                            surface,
                            entries,
                            restored_paths.get(surface),
                        ) and raw_valid
                    if isinstance(entries, dict):
                        verified_entries[surface] = entries
                if not raw_valid:
                    self._fallback_surfaces_cache = frozenset()
                    return self._fallback_surfaces_cache

                partitioned: dict[str, dict] = {}
                expanded_since: dict[str, str] = {}
                for surface, entries in verified_entries.items():
                    targets = (
                        frozenset({"ci_core", "ci_analytics", "ci_gating"})
                        if surface == "ci_core"
                        else frozenset({surface})
                    )
                    source_since = fallback_since[surface]
                    for target in targets:
                        existing_since = expanded_since.get(target)
                        if (
                            existing_since is None
                            or _parse_timestamp(source_since)
                            < _parse_timestamp(existing_since)
                        ):
                            expanded_since[target] = source_since
                    for relative, descriptor in entries.items():
                        owners = [
                            target
                            for target in targets
                            if _publication_spec_owns_path(
                                _pre_queue_split_spec(target), relative
                            )
                        ]
                        if len(owners) != 1:
                            return reject(
                                "pre-analytics fallback path lacks one active owner"
                            )
                        owner = owners[0]
                        target_entries = partitioned.setdefault(owner, {})
                        if relative in target_entries:
                            return reject(
                                "pre-analytics fallback path is duplicated"
                            )
                        target_entries[relative] = descriptor

                expanded_fallback = set(expanded_since)
                for surface in sorted(expanded_fallback):
                    entries = partitioned.get(surface, {})
                    expected = (
                        _publication_expected_paths(
                            self.root, _pre_queue_split_spec(surface)
                        )
                        - ignored_watcher_state_paths(surface)
                    )
                    missing = expected - set(entries)
                    if surface == "ci_gating" and missing == {
                        "data/vllm/ci/gating_nightlies.json"
                    }:
                        # Early schema-v2 gating-only states predate nightly's
                        # move into this surface. Add that one proof only when
                        # the deployed bytes still match immutable HEAD.
                        descriptor = _publication_head_descriptor(
                            self.root,
                            "data/vllm/ci/gating_nightlies.json",
                        )
                        if descriptor is not None:
                            entries["data/vllm/ci/gating_nightlies.json"] = (
                                descriptor
                            )
                    if set(entries) != expected:
                        return reject(
                            f"pre-analytics fallback partition for {surface} is incomplete",
                            code="publication-fallback-manifest-mismatch",
                        )
                fallback_surfaces = expanded_fallback
                fallback_since = expanded_since
                manifest = partitioned
                restored_paths = {
                    surface: sorted(entries)
                    for surface, entries in partitioned.items()
                }
            else:
                fallback_surfaces = fallback_set

            queue_split_contract = (
                _uses_declared_publication_domain()
                and surface_contract_version
                in (None, PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION)
            )
            if queue_split_contract and QUEUE_LIVE_SURFACE in fallback_surfaces:
                # Contract v4 restored live observations and three independent
                # companion collectors as one monolithic ``queue`` transaction.
                # Verify that old proof in full before assigning any descriptor
                # or fallback clock to its narrower v5 owner. Otherwise a
                # partial or tampered v4 manifest could manufacture a valid v5
                # stale-source waiver.
                verified_entries: dict[str, dict] = {}
                raw_valid = True
                for surface in sorted(fallback_surfaces):
                    spec = (
                        PRE_QUEUE_SPLIT_SURFACE_SPEC
                        if surface == QUEUE_LIVE_SURFACE
                        else _historical_publication_specs()[surface]
                    )
                    entries = _migrated_publication_manifest_entries(
                        surface, manifest[surface]
                    )
                    raw_valid = verify_manifest(
                        surface, spec, manifest[surface]
                    ) and raw_valid
                    if restored_paths is not None:
                        raw_valid = verify_restored_paths(
                            surface,
                            entries,
                            restored_paths.get(surface),
                        ) and raw_valid
                    if isinstance(entries, dict):
                        verified_entries[surface] = entries
                if not raw_valid:
                    self._fallback_surfaces_cache = frozenset()
                    return self._fallback_surfaces_cache

                partitioned = {}
                expanded_since: dict[str, str] = {}
                for surface, entries in verified_entries.items():
                    targets = (
                        QUEUE_SPLIT_SURFACES
                        if surface == QUEUE_LIVE_SURFACE
                        else frozenset({surface})
                    )
                    source_since = fallback_since[surface]
                    for target in targets:
                        expanded_since[target] = source_since
                    for relative, descriptor in entries.items():
                        owners = [
                            target
                            for target in targets
                            if _publication_spec_owns_path(
                                _historical_publication_specs()[target], relative
                            )
                        ]
                        if len(owners) != 1:
                            return reject(
                                "pre-queue-split fallback path lacks one active owner"
                            )
                        owner = owners[0]
                        target_entries = partitioned.setdefault(owner, {})
                        if relative in target_entries:
                            return reject(
                                "pre-queue-split fallback path is duplicated"
                            )
                        target_entries[relative] = descriptor

                expanded_fallback = set(expanded_since)
                for surface in sorted(expanded_fallback):
                    entries = partitioned.get(surface, {})
                    expected = (
                        _publication_expected_paths(
                            self.root, _historical_publication_specs()[surface]
                        )
                        - ignored_watcher_state_paths(surface)
                    )
                    if set(entries) != expected:
                        return reject(
                            f"pre-queue-split fallback partition for {surface} "
                            "is incomplete",
                            code="publication-fallback-manifest-mismatch",
                        )
                fallback_surfaces = expanded_fallback
                fallback_since = expanded_since
                manifest = partitioned
                restored_paths = {
                    surface: sorted(entries)
                    for surface, entries in partitioned.items()
                }
            if _publication_fallback_closure(fallback_surfaces) != fallback_surfaces:
                return reject(
                    "schema-v2 fallback omits a required dependent surface"
                )
            if not fallback_surfaces:
                self._fallback_surfaces_cache = frozenset()
                return self._fallback_surfaces_cache
            valid = True
            for surface in sorted(fallback_surfaces):
                migrated_entries = _migrated_publication_manifest_entries(
                    surface, manifest[surface]
                )
                valid = verify_manifest(
                    surface, proof_specs[surface], manifest[surface]
                ) and valid
                if restored_paths is not None:
                    valid = verify_restored_paths(
                        surface,
                        migrated_entries,
                        restored_paths.get(surface),
                    ) and valid
            if not valid:
                self._fallback_surfaces_cache = frozenset()
                return self._fallback_surfaces_cache

        # Every legacy proof was verified in full above before retirement.
        fallback_surfaces -= set(RETIRED_SURFACES)
        now = datetime.now(timezone.utc)
        valid = True
        for surface in sorted(fallback_surfaces - set(declared_unavailable)):
            since = _parse_timestamp(fallback_since[surface])
            age_hours = (now - since).total_seconds() / 3600 if since else float("inf")
            if age_hours > PUBLICATION_FALLBACK_MAX_AGE_HOURS:
                self.error(
                    "publication-fallback-expired",
                    (
                        f"{surface} has used last-known-good data for {age_hours:.1f}h; "
                        f"the hard limit is {PUBLICATION_FALLBACK_MAX_AGE_HOURS}h"
                    ),
                    self.rel(path),
                    context={"surface": surface},
                )
                valid = False
        self._fallback_surfaces_cache = (
            frozenset(fallback_surfaces) if valid else frozenset()
        )
        self._unavailable_codes = {
            surface: codes
            for surface, codes in declared_unavailable.items()
            if surface in self._fallback_surfaces_cache
        }
        return self._fallback_surfaces_cache

    def audit_publication_surface_files(self) -> None:
        """Parse every atomic source input before it can be selected as current."""
        inspected: set[str] = set()
        for spec in SURFACE_SPECS.values():
            paths: list[tuple[str, bool]] = [
                *((relative, True) for relative in spec.required_paths),
                *((relative, False) for relative in spec.optional_paths),
            ]
            paths.extend(
                (candidate.relative_to(self.root).as_posix(), False)
                for pattern in spec.globs
                for candidate in self.root.glob(pattern)
                if candidate.is_file()
            )
            for relative, required in paths:
                if relative in inspected:
                    continue
                inspected.add(relative)
                path = self.root / relative
                if not path.is_file():
                    if required:
                        self.error(
                            "publication-source-missing",
                            f"atomic publication source {relative} is missing",
                            relative,
                        )
                    continue
                if relative.endswith(".json"):
                    payload = self.load_json(relative, None)
                    if payload is None:
                        continue
                    required_keys = PUBLICATION_SURFACE_REQUIRED_KEYS.get(relative)
                    if relative == "data/vllm/ci/shard_bases.json" and (
                        not isinstance(payload, list)
                        or (not payload and not self.shard_catalog_declares_no_bases())
                        or any(
                            not isinstance(base, str) or not base.strip()
                            for base in payload
                        )
                    ):
                        self.error(
                            "publication-source-shape",
                            (
                                "shard_bases.json must be a list of labels, empty only "
                                "when shard_base_catalog.json declares no bases"
                            ),
                            relative,
                        )
                    if required_keys:
                        if not isinstance(payload, dict):
                            self.error(
                                "publication-source-shape",
                                f"{relative} must be a JSON object",
                                relative,
                            )
                        elif missing := required_keys - set(payload):
                            self.error(
                                "publication-source-shape",
                                f"{relative} is missing required keys {sorted(missing)}",
                                relative,
                            )
                elif relative.endswith(".jsonl"):
                    self.load_jsonl(relative)

    def _validate_shard_evidence(
        self,
        catalog: dict[str, Any],
        catalog_path: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Validate complete, provisional, and unavailable evidence states."""
        evidence = catalog.get("evidence")

        def invalid(message: str) -> tuple[None, None]:
            self.error(
                "publication-source-shape",
                f"{catalog_path} evidence {message}",
                catalog_path,
            )
            return None, None

        if not isinstance(evidence, dict):
            return invalid("must be a JSON object")
        if missing := SHARD_EVIDENCE_REQUIRED_KEYS - set(evidence):
            return invalid(f"is missing required keys {sorted(missing)}")

        pipeline = evidence.get("pipeline")
        build_number = evidence.get("build_number")
        build_commit = evidence.get("build_commit")
        build_state = evidence.get("build_state")
        roster_complete = evidence.get("roster_complete")
        result_file = evidence.get("result_file")
        job_names = evidence.get("job_names")
        if pipeline != "amd":
            return invalid("must identify the amd pipeline")
        if (
            isinstance(build_number, bool)
            or not isinstance(build_number, int)
            or build_number < 0
        ):
            return invalid("build_number must be a non-negative integer")
        if not isinstance(build_commit, str):
            return invalid("build_commit must be a string")
        if not isinstance(build_state, str) or not build_state:
            return invalid("build_state must be a non-empty string")
        if type(roster_complete) is not bool:
            return invalid("roster_complete must be a boolean")
        if not isinstance(result_file, str):
            return invalid("result_file must be a string")
        if (
            not isinstance(job_names, list)
            or any(not isinstance(name, str) or not name for name in job_names)
            or job_names != sorted(set(job_names))
        ):
            return invalid("job_names must be a sorted list of unique non-empty strings")

        if build_number == 0:
            if (
                build_commit
                or build_state != "unavailable"
                or roster_complete
                or result_file
                or job_names
            ):
                return invalid(
                    "build #0 must use the exact unavailable sentinel state"
                )
            return evidence, "unavailable"

        if not FULL_COMMIT_SHA_RE.fullmatch(build_commit.casefold()):
            return invalid("build_commit must be a full 40-character SHA")
        if not roster_complete:
            if result_file:
                return invalid("provisional evidence must not reference a result_file")
            return evidence, "provisional"

        if build_state.casefold() not in SHARD_TERMINAL_BUILD_STATES and not (
            build_state.casefold() in AMD_COMPLETE_RUNNING_BUILD_STATES
            and evidence.get("amd_complete") is True
        ):
            return invalid("complete evidence must identify a terminal or AMD-complete running build state")
        if (
            not result_file
            or Path(result_file).name != result_file
            or not SHARD_RESULT_FILE_RE.fullmatch(result_file)
        ):
            return invalid(
                "complete evidence result_file must be a canonical AMD JSONL basename"
            )
        if not job_names:
            return invalid("complete evidence must include at least one job name")

        source = catalog.get("source")
        source_commit = str(
            source.get("commit_sha") if isinstance(source, dict) else ""
        ).casefold()
        if (
            not FULL_COMMIT_SHA_RE.fullmatch(source_commit)
            or source_commit != build_commit.casefold()
        ):
            self.error(
                "shard-config-evidence-mismatch",
                (
                    "shard definitions are not pinned to the AMD evidence "
                    f"commit ({source_commit or 'missing'} != "
                    f"{build_commit.casefold() or 'missing'})"
                ),
                catalog_path,
            )
            return None, None
        return evidence, "complete"

    def shard_catalog_declares_no_bases(self) -> bool:
        relpath = "data/vllm/ci/shard_base_catalog.json"
        if not (self.root / relpath).is_file():
            return False
        catalog = self.load_json(relpath, {})
        return isinstance(catalog, dict) and catalog.get("normalization_bases") == []

    def audit_shard_bases(self) -> None:
        """Keep AMD-owned shard normalization aligned with AMD evidence."""
        relpath = "data/vllm/ci/shard_bases.json"
        bases = self.load_json(relpath, [])
        catalog_path = "data/vllm/ci/shard_base_catalog.json"
        catalog = (
            self.load_json(catalog_path, {})
            if (self.root / catalog_path).exists()
            else {}
        )
        if not isinstance(catalog, dict) or not catalog:
            self.warning(
                "shard-base-catalog-missing",
                "pipeline shard provenance is unavailable; skipping runtime absence audit",
                catalog_path,
            )
            return
        evidence, evidence_state = self._validate_shard_evidence(
            catalog,
            catalog_path,
        )
        if evidence is None:
            return
        if evidence_state == "unavailable":
            self.warning(
                "shard-evidence-unavailable",
                "AMD shard evidence is unavailable; skipping runtime absence checks",
                catalog_path,
            )
            return
        if evidence_state == "provisional":
            self.warning(
                "shard-evidence-provisional",
                "AMD shard roster is incomplete; absence checks are provisional",
                catalog_path,
            )
            return
        latest = self.latest_result_file("amd")
        if not isinstance(bases, list) or not bases or latest is None:
            return
        audited_bases = bases
        if isinstance(catalog, dict):
            pipelines = catalog.get("pipelines")
            if isinstance(pipelines, dict) and isinstance(pipelines.get("amd"), list):
                audited_bases = pipelines["amd"]
            result_file = str(evidence.get("result_file") or "")
            latest = self.root / "data/vllm/ci/test_results" / result_file
        from vllm.ci import analyzer

        previous = list(analyzer._SHARD_BASES)
        try:
            analyzer.set_shard_bases(bases)
            roster_names = evidence.get("job_names")
            if isinstance(roster_names, list):
                normalized = {
                    analyzer._normalize_job_name(str(name or ""))
                    for name in roster_names
                }
            else:
                normalized = {
                    analyzer._normalize_job_name(str(row.get("job_name") or ""))
                    for row in self.load_jsonl(self.rel(latest))
                }
        finally:
            analyzer.set_shard_bases(previous)
        unused = sorted(
            str(base).casefold()
            for base in audited_bases
            if not any(name.startswith(str(base).casefold()) for name in normalized)
        )
        definitions = catalog.get("definitions") if isinstance(catalog, dict) else []
        optional_bases = {
            str(row.get("base") or "").casefold()
            for row in definitions or []
            if isinstance(row, dict)
            and row.get("pipeline") == "amd"
            and row.get("optional") is True
        }
        required_bases = {
            str(row.get("base") or "").casefold()
            for row in definitions or []
            if isinstance(row, dict)
            and row.get("pipeline") == "amd"
            and row.get("optional") is not True
        }
        optional_bases -= required_bases
        optional_unused = sorted(set(unused) & optional_bases)
        unused = sorted(set(unused) - optional_bases)
        if optional_unused:
            self.warning(
                "shard-bases-optional-unobserved",
                (
                    f"{len(optional_unused)} optional AMD shard bases are absent "
                    f"from completed AMD evidence: {optional_unused}"
                ),
                relpath,
            )
        if unused:
            self.degradation(
                "shard-bases-unused",
                (
                    f"{len(unused)} AMD shard bases are absent from the latest AMD test "
                    f"evidence: {unused}"
                ),
                relpath,
            )

    def operations_snapshot_path(self) -> Path:
        """Resolve the production gzip source or a legacy raw test fixture."""
        if self._operations_snapshot_path_resolved:
            assert self._operations_snapshot_path_cache is not None
            return self._operations_snapshot_path_cache

        raw = self.root / OPERATIONS_RAW_DATA_PATH
        compressed = self.root / OPERATIONS_GZIP_DATA_PATH
        if raw.exists() and compressed.exists():
            self.error(
                "operations-source-ambiguous",
                "Both raw and gzip Operations snapshots exist; exactly one is allowed",
                OPERATIONS_GZIP_DATA_PATH,
            )
            selected = compressed
        elif compressed.exists():
            selected = compressed
        else:
            # Raw remains supported for small, ordinary unit fixtures. Choosing
            # it when neither exists also preserves the established missing-file
            # path in audit diagnostics.
            selected = raw
        self._operations_snapshot_path_cache = selected
        self._operations_snapshot_path_resolved = True
        return selected

    def load_operations_snapshot(self, default: Any = None) -> Any:
        path = self.operations_snapshot_path()
        if path in self._json_cache:
            return self._json_cache[path]
        relpath = self.rel(path)
        try:
            # Keep this dependency out of the DNS-only ``python -S`` entrypoint.
            from vllm.build_operations_snapshot import load_snapshot_payload

            data = load_snapshot_payload(path)
        except FileNotFoundError:
            self.error("missing-json", f"{relpath} is missing", relpath)
            return default
        except (EOFError, OSError, RuntimeError, UnicodeError, ValueError) as exc:
            self.error(
                "invalid-json",
                f"{relpath} is not a valid bounded Operations snapshot: {exc}",
                relpath,
            )
            return default
        self._json_cache[path] = data
        return data

    def load_json(self, relpath: str, default: Any = None) -> Any:
        if relpath == OPERATIONS_RAW_DATA_PATH:
            return self.load_operations_snapshot(default)
        path = self.root / relpath
        if path in self._json_cache:
            return self._json_cache[path]
        try:
            data = json.loads(
                path.read_text(),
                parse_constant=_reject_nonfinite_json_constant,
            )
        except FileNotFoundError:
            self.error("missing-json", f"{relpath} is missing", relpath)
            return default
        except (UnicodeError, ValueError) as exc:
            self.error("invalid-json", f"{relpath} is not valid JSON: {exc}", relpath)
            return default
        self._json_cache[path] = data
        return data

    def load_jsonl(self, relpath: str) -> list[dict[str, Any]]:
        path = self.root / relpath
        rows: list[dict[str, Any]] = []
        try:
            lines = path.read_text().splitlines()
        except FileNotFoundError:
            self.error("missing-jsonl", f"{relpath} is missing", relpath)
            return rows
        for line_no, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(
                    line,
                    parse_constant=_reject_nonfinite_json_constant,
                )
            except ValueError as exc:
                self.error(
                    "invalid-jsonl-row",
                    f"{relpath}:{line_no} is not valid JSON: {exc}",
                    relpath,
                )
                continue
            if isinstance(row, dict):
                rows.append(row)
            else:
                self.error(
                    "invalid-jsonl-row",
                    f"{relpath}:{line_no} is {type(row).__name__}, expected object",
                    relpath,
                )
        return rows

    def latest_result_file(self, suffix: str) -> Path | None:
        directory = self.root / "data/vllm/ci/test_results"
        health_path = self.root / "data/vllm/ci/ci_health.json"
        if health_path.exists():
            health = _mapping(self.load_json(self.rel(health_path), {}))
            section = _mapping(health.get(suffix))
            signal = _mapping(section.get("latest_test_signal_build") or section.get("latest_build"))
            number = signal.get("build_number") or signal.get("number")
            if signal.get("branch") == "main" and _buildkite_url_matches(signal.get("build_url") or signal.get("web_url"), "ci", number):
                date = signal.get("date")
                if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                    created = _parse_timestamp(signal.get("created_at"))
                    date = ((created + timedelta(days=1)) if created and created.hour >= 12 else created).strftime("%Y-%m-%d") if created else None
                if date:
                    exact = directory / f"{date}_{suffix}.jsonl"
                    return exact if exact.is_file() else None
        paths = sorted(directory.glob(f"*_{suffix}.jsonl"))
        return paths[-1] if paths else None

    def build_numbers_in_jsonl(self, path: Path | None) -> set[int]:
        if path is None:
            return set()
        numbers: set[int] = set()
        for raw in path.read_text().splitlines():
            if not raw.strip():
                continue
            try:
                row = json.loads(
                    raw,
                    parse_constant=_reject_nonfinite_json_constant,
                )
            except ValueError:
                continue
            try:
                numbers.add(int(row.get("build_number") or 0))
            except (TypeError, ValueError):
                continue
        return {n for n in numbers if n}

    def audit_data_inventory(self) -> None:
        inventory: list[dict[str, Any]] = []
        for spec in DATA_SPECS:
            path = (
                self.operations_snapshot_path()
                if spec.relpath == OPERATIONS_RAW_DATA_PATH
                else self.root / spec.relpath
            )
            exists = path.exists()
            inventory.append(
                {
                    "path": spec.relpath,
                    "exists": exists,
                    "description": spec.description,
                    "producers": spec.producers,
                    "consumers": spec.consumers,
                }
            )
            if not exists:
                self.error("missing-data-file", f"{spec.relpath} is missing", spec.relpath)
                continue

            if spec.relpath.endswith(".json"):
                payload = (
                    self.load_operations_snapshot({})
                    if spec.relpath == OPERATIONS_RAW_DATA_PATH
                    else self.load_json(spec.relpath, {})
                )
                if isinstance(payload, dict):
                    missing = set(spec.required_keys) - set(payload.keys())
                    if missing:
                        self.error(
                            "missing-data-keys",
                            f"{spec.relpath} missing required keys {sorted(missing)}",
                            spec.relpath,
                        )
                else:
                    self.error(
                        "data-shape",
                        f"{spec.relpath} is {type(payload).__name__}, expected object",
                        spec.relpath,
                    )
            elif spec.relpath.endswith(".jsonl"):
                if not self.load_jsonl(spec.relpath):
                    self.error("empty-jsonl", f"{spec.relpath} has no valid rows", spec.relpath)

        self.report.metrics["data_inventory"] = inventory

    def audit_data_lineage(self) -> None:
        """Check that each data file's listed producers and consumers exist."""
        for spec in DATA_SPECS:
            basename = Path(spec.relpath).name
            producer_mentions = False
            for producer in spec.producers:
                producer_path = self.root / producer
                if not producer_path.exists():
                    self.error("missing-producer", f"Producer {producer} is missing", producer)
                    continue
                if basename in producer_path.read_text(errors="ignore"):
                    producer_mentions = True
            if not producer_mentions:
                self.warning(
                    "producer-lineage",
                    f"No listed producer mentions {basename}; lineage may be stale",
                    spec.relpath,
                )
            for consumer in spec.consumers:
                consumer_path = self.root / consumer
                if not consumer_path.exists():
                    self.error("missing-consumer", f"Consumer {consumer} is missing", consumer)
                    continue
                if basename not in consumer_path.read_text(errors="ignore"):
                    self.warning(
                        "consumer-lineage",
                        f"{consumer} does not mention {basename}; frontend contract may be stale",
                        consumer,
                    )

    def audit_publication_size(self) -> None:
        """Keep the static publication below explicit per-file and total budgets."""
        manifest_path = self.root / "config/public_data_manifest.json"
        try:
            manifest = json.loads(
                manifest_path.read_text(),
                parse_constant=_reject_nonfinite_json_constant,
            )
        except (OSError, ValueError) as exc:
            self.error(
                "public-manifest-invalid",
                f"Could not read the public data manifest: {exc}",
                self.rel(manifest_path),
            )
            return

        data_root = self.root / "data"
        published_sizes: dict[str, int] = {}
        for manifest_field in ("required_files", "optional_files"):
            for relative in manifest.get(manifest_field) or []:
                path = data_root / str(relative)
                if path.is_file():
                    published_sizes[str(relative)] = path.stat().st_size
        for pattern in manifest.get("optional_globs") or []:
            for path in data_root.glob(str(pattern)):
                if path.is_file():
                    published_sizes[path.relative_to(data_root).as_posix()] = (
                        path.stat().st_size
                    )

        projected_budgets: dict[str, int] = {}
        projected_files = manifest.get("projected_files") or []
        if not isinstance(projected_files, list):
            self.error(
                "public-manifest-projections",
                "public_data_manifest.json projected_files must be a list",
                "config/public_data_manifest.json",
            )
            projected_files = []
        for index, descriptor in enumerate(projected_files):
            if not isinstance(descriptor, dict):
                self.error(
                    "public-manifest-projection",
                    f"projected_files[{index}] must be an object",
                    "config/public_data_manifest.json",
                )
                continue
            relative = descriptor.get("path")
            maximum = descriptor.get("max_bytes")
            safe_path = (
                isinstance(relative, str)
                and bool(relative)
                and not PurePosixPath(relative).is_absolute()
                and ".." not in PurePosixPath(relative).parts
            )
            if not safe_path or (
                isinstance(maximum, bool)
                or not isinstance(maximum, int)
                or maximum <= 0
            ):
                self.error(
                    "public-manifest-projection",
                    (
                        f"projected_files[{index}] needs a safe path and positive "
                        "integer max_bytes"
                    ),
                    "config/public_data_manifest.json",
                )
                continue
            # The source at data/<path> is the full private build input. It may
            # be much larger than the bounded artifact written to _site, so use
            # the projection contract's ceiling for the public-site estimate.
            published_sizes[relative] = maximum
            projected_budgets[relative] = maximum

        operations_manifest_path = (
            self.root / "data/vllm/ci/operations_v2_manifest.json"
        )
        operations_manifest = (
            self.load_json("data/vllm/ci/operations_v2_manifest.json", {})
            if operations_manifest_path.exists()
            else {}
        )
        if isinstance(operations_manifest, dict):
            for descriptor in _mapping(operations_manifest.get("sections")).values():
                if not isinstance(descriptor, dict) or not descriptor.get("path"):
                    continue
                relative = f"vllm/ci/{descriptor['path']}"
                published_sizes[relative] = _safe_int(descriptor.get("bytes"))
            org_descriptor = _mapping(
                operations_manifest.get("organization_summary")
            )
            if org_descriptor.get("path"):
                relative = f"vllm/ci/{org_descriptor['path']}"
                published_sizes[relative] = _safe_int(org_descriptor.get("bytes"))

        for relative, size in sorted(published_sizes.items()):
            if size > PUBLIC_FILE_HARD_BYTES:
                self.error(
                    "public-file-budget",
                    (
                        f"{relative} is {size} bytes; the public-file hard budget is "
                        f"{PUBLIC_FILE_HARD_BYTES} bytes"
                    ),
                    f"data/{relative}",
                )
            elif size > PUBLIC_FILE_WARN_BYTES:
                self.warning(
                    "public-file-near-budget",
                    (
                        f"{relative} is {size} bytes; warning budget is "
                        f"{PUBLIC_FILE_WARN_BYTES} bytes"
                    ),
                    f"data/{relative}",
                )

        total = sum(published_sizes.values())
        if total > PUBLIC_SITE_WARN_BYTES:
            self.warning(
                "public-site-payload",
                (
                    f"Allowlisted public data is approximately {total} bytes; "
                    f"warning budget is {PUBLIC_SITE_WARN_BYTES} bytes"
                ),
                "config/public_data_manifest.json",
            )
        self.report.metrics["publication_size"] = {
            "estimated_bytes": total,
            "projected_budget_bytes": sum(projected_budgets.values()),
            "projected_files": projected_budgets,
            "largest_files": dict(
                sorted(
                    published_sizes.items(),
                    key=lambda item: (-item[1], item[0]),
                )[:10]
            ),
        }

    def _amd_signal_collection_timestamp(
        self, payload: dict, source: dict, result_at: datetime, relpath: str,
    ) -> datetime | None:
        """Verify collection freshness independently of the last test result.

        The result clock belongs to a completed nightly and must never advance
        merely because a collector checked it again. Older snapshot schemas
        omitted the collection clock; derive it only from the same embedded
        CI-health source and its actual payload, never the snapshot build time.
        """
        context = {"source": "amd_test_signal"}

        def invalid(message: str) -> None:
            self.error("operations-source-provenance", message, relpath, context=context)

        def aware_timestamp(value: Any) -> datetime | None:
            if not isinstance(value, str) or not value.strip():
                return None
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError:
                return None
            return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None

        summary = _mapping(_mapping(payload.get("amd_test_health")).get("summary"))
        if (
            source.get("timestamp_source") != "amd_test_health.summary.latest_observed_at"
            or aware_timestamp(source.get("timestamp")) != result_at
            or aware_timestamp(summary.get("latest_observed_at")) != result_at
        ):
            invalid("AMD test signal result timestamp must match its original result observation")
            return None

        health_source = _mapping(_mapping(payload.get("sources")).get("ci_health"))
        health_at = aware_timestamp(health_source.get("timestamp"))
        health = _mapping(self.load_json("data/vllm/ci/ci_health.json", {}))
        raw_health_at = aware_timestamp(health.get("generated_at"))
        if (
            health_at is None
            or raw_health_at != health_at
            or health_source.get("path") != "ci_health.json"
            or health_source.get("timestamp_source") not in {"payload", "ci_health.generated_at"}
        ):
            invalid("AMD test signal collection must match the actual CI-health payload observation")
            return None

        has_collection = "collected_at" in source
        has_provenance = "collection_timestamp_source" in source
        if has_collection or has_provenance:
            if (
                not has_collection
                or not has_provenance
                or aware_timestamp(source.get("collected_at")) != health_at
                or source.get("collection_timestamp_source") != "ci_health.generated_at"
            ):
                invalid("AMD test signal collection timestamp and provenance are inconsistent")
                return None
        if result_at > health_at + timedelta(hours=1):
            invalid("AMD test signal result observation is newer than its collecting CI-health payload")
            return None
        return health_at

    def audit_operations_v2(self) -> None:
        relpath = "data/vllm/ci/operations_v2.json"
        payload = self.load_json(relpath, {})
        if not isinstance(payload, dict):
            return
        if payload.get("schema_version") != 2:
            self.error(
                "operations-schema",
                "Operations snapshot must use schema_version 2",
                relpath,
            )
        if payload.get("hardware_scope") != "amd_mi_gpu":
            self.error("current-runtime-hardware-scope", "Operations runtime aggregates require explicit AMD MI GPU source authority", relpath)

        generated_at = _parse_timestamp(payload.get("generated_at"))
        source_ages: dict[str, float] = {}
        result_ages: dict[str, float] = {}
        if generated_at is not None:
            sources = _mapping(payload.get("sources"))
            for source_name in sorted(OPERATIONS_FRESH_SOURCE_KEYS):
                source = _mapping(sources.get(source_name))
                source_at = _parse_timestamp(source.get("timestamp"))
                if source_at is None:
                    # An attested unavailable surface publishes its sources
                    # without a clock on purpose.
                    if (
                        source.get("unavailable_reason") == UNAVAILABLE_SOURCE_REASON
                        and SOURCE_SURFACES.get(source_name) in self.unavailable_surfaces()
                    ):
                        continue
                    self.error(
                        "operations-source-timestamp",
                        f"operations source {source_name} has no valid timestamp",
                        relpath,
                        context={"source": source_name},
                    )
                    continue
                if source.get("timestamp_source") in {
                    None,
                    "",
                    "file_mtime",
                    "missing",
                }:
                    self.error(
                        "operations-source-provenance",
                        (
                            f"operations source {source_name} freshness comes from "
                            f"{source.get('timestamp_source') or 'an unspecified source'}; "
                            "a payload observation timestamp is required"
                        ),
                        relpath,
                        context={"source": source_name},
                    )
                if source_name == "amd_test_signal":
                    result_ages[source_name] = round(
                        (generated_at - source_at).total_seconds() / 3600, 2,
                    )
                    collection_at = self._amd_signal_collection_timestamp(
                        payload, source, source_at, relpath,
                    )
                    if collection_at is None:
                        continue
                    source_at = collection_at
                age_hours = (generated_at - source_at).total_seconds() / 3600
                source_ages[source_name] = round(age_hours, 2)
                if age_hours < -1:
                    self.error(
                        "operations-source-from-future",
                        (
                            f"operations source {source_name} is {-age_hours:.1f}h newer "
                            "than the snapshot that embeds it"
                        ),
                        relpath,
                        context={"source": source_name},
                    )
                max_age_hours = OPERATIONS_SOURCE_MAX_AGE_OVERRIDES.get(
                    source_name, OPERATIONS_SOURCE_MAX_AGE_HOURS
                )
                if age_hours >= -1 and age_hours > max_age_hours:
                    source_surface = SOURCE_SURFACES.get(source_name)
                    context = {"source": source_name}
                    if (
                        source_surface in self.fallback_surfaces()
                        and age_hours <= PUBLICATION_FALLBACK_MAX_AGE_HOURS
                    ):
                        self.warning(
                            "operations-stale-source-fallback",
                            (
                                f"operations source {source_name} is {age_hours:.1f}h older "
                                "than the snapshot because its source surface is using "
                                "last-known-good data"
                            ),
                            relpath,
                            context=context,
                        )
                    else:
                        self.error(
                            "operations-stale-source",
                            (
                                f"operations source {source_name} is {age_hours:.1f}h older "
                                f"than the snapshot; maximum is {max_age_hours}h"
                            ),
                            relpath,
                            context=context,
                        )

        amd_test_health = _mapping(payload.get("amd_test_health"))
        if amd_test_health.get("hardware_scope") != "amd_mi_gpu" or amd_test_health.get("job_scope") != "amd_gpu":
            self.error("current-runtime-hardware-scope", "AMD test health must be recomputed from the MI GPU roster", relpath)
        amd_health_summary = _mapping(amd_test_health.get("summary"))
        amd_latest_logical_counts = _mapping(
            amd_health_summary.get("latest_test_group_counts")
        )
        amd_health_builds = _rows(amd_test_health.get("builds"))
        amd_health_catalog = _rows(amd_test_health.get("group_catalog"))
        if amd_test_health:
            retained_count = _safe_int(
                amd_health_summary.get("retained_group_count")
                or amd_health_summary.get("union_group_count")
                or amd_health_summary.get("group_count")
            )
            declared_catalog_counts = {
                "retained_group_count": _safe_int(
                    amd_health_summary.get("retained_group_count"), retained_count
                ),
                "group_count": _safe_int(amd_health_summary.get("group_count")),
                "union_group_count": _safe_int(
                    amd_health_summary.get("union_group_count")
                ),
            }
            for field_name, declared in declared_catalog_counts.items():
                if declared != len(amd_health_catalog):
                    self.error(
                        "operations-amd-retained-count",
                        (
                            f"amd_test_health.summary.{field_name}={declared} but "
                            f"the retained catalog has {len(amd_health_catalog)} rows"
                        ),
                        relpath,
                    )
            if (
                "retained_job_variant_count" in amd_health_summary
                and _safe_int(
                    amd_health_summary.get("retained_job_variant_count")
                ) != retained_count
            ):
                self.error(
                    "operations-amd-retained-job-variant-alias",
                    "retained job-variant count disagrees with the legacy catalog count",
                    relpath,
                )

            if _safe_int(amd_health_summary.get("build_count")) != len(amd_health_builds):
                self.error(
                    "operations-amd-build-count",
                    (
                        f"amd_test_health.summary.build_count="
                        f"{amd_health_summary.get('build_count')} but "
                        f"{len(amd_health_builds)} build rows are published"
                    ),
                    relpath,
                )

            latest_counts = _mapping(amd_health_summary.get("latest_state_counts"))
            latest_count = _safe_int(amd_health_summary.get("latest_group_count"))
            latest_job_variant_count = _safe_int(
                amd_health_summary.get("latest_job_variant_count"),
                latest_count,
            )
            latest_job_variant_counts = _mapping(
                amd_health_summary.get("latest_job_variant_state_counts")
            )
            if latest_job_variant_count != latest_count:
                self.error(
                    "operations-amd-latest-job-variant-alias",
                    "latest job-variant count disagrees with latest_group_count",
                    relpath,
                )
            if latest_job_variant_counts and any(
                _safe_int(latest_job_variant_counts.get(state))
                != _safe_int(latest_counts.get(state))
                for state in ("passed", "soft", "hard", "unknown")
            ):
                self.error(
                    "operations-amd-latest-job-variant-state-alias",
                    "latest job-variant state counts disagree with legacy state counts",
                    relpath,
                )
            latest_state_total = sum(
                _safe_int(latest_counts.get(state))
                for state in ("passed", "soft", "hard", "unknown")
            )
            if latest_count != latest_state_total:
                self.error(
                    "operations-amd-latest-state-count",
                    (
                        f"latest_group_count={latest_count} but latest state counts "
                        f"sum to {latest_state_total}"
                    ),
                    relpath,
                )

            latest_build_number = _safe_int(
                amd_health_summary.get("latest_build_number")
            )
            logical_counts = amd_latest_logical_counts
            if logical_counts:
                required_logical_fields = {
                    "available",
                    "build_number",
                    "job_variant_build_number",
                    "test_signal_build_number",
                    "total",
                    "passing",
                    "non_passing",
                    "passing_all",
                    "partial",
                    "pass_percentage",
                    "source",
                    "reason",
                }
                missing_logical_fields = required_logical_fields - set(logical_counts)
                if missing_logical_fields:
                    self.error(
                        "operations-amd-logical-group-shape",
                        (
                            "latest logical test-group counts omit "
                            f"{sorted(missing_logical_fields)}"
                        ),
                        relpath,
                    )
                if logical_counts.get("source") != (
                    "ci_health.amd.latest_test_signal_build"
                ):
                    self.error(
                        "operations-amd-logical-group-source",
                        "latest logical test groups must come from the test-signal build",
                        relpath,
                    )
                if _safe_int(
                    logical_counts.get("job_variant_build_number")
                ) != latest_build_number:
                    self.error(
                        "operations-amd-logical-group-job-build",
                        "logical group counts do not identify the latest job-variant build",
                        relpath,
                    )
                if logical_counts.get("available") is True:
                    logical_build = _safe_int(logical_counts.get("build_number"))
                    signal_build = _safe_int(
                        logical_counts.get("test_signal_build_number")
                    )
                    if not (
                        logical_build
                        == signal_build
                        == latest_build_number
                    ):
                        self.error(
                            "operations-amd-logical-group-build-mismatch",
                            (
                                "available logical test-group counts must match the "
                                "latest exact job-variant build"
                            ),
                            relpath,
                        )
                    logical_total = _safe_int(logical_counts.get("total"), -1)
                    logical_passing = _safe_int(logical_counts.get("passing"), -1)
                    logical_non_passing = _safe_int(
                        logical_counts.get("non_passing"), -1
                    )
                    logical_passing_all = _safe_int(
                        logical_counts.get("passing_all"), -1
                    )
                    logical_partial = _safe_int(
                        logical_counts.get("partial"), -1
                    )
                    if not (
                        0 <= logical_passing_all <= logical_passing <= logical_total
                        and logical_non_passing == logical_total - logical_passing
                        and logical_passing_all + logical_partial == logical_passing
                    ):
                        self.error(
                            "operations-amd-logical-group-counts",
                            "latest logical test-group counts are internally inconsistent",
                            relpath,
                        )
                    if logical_total > latest_job_variant_count:
                        self.error(
                            "operations-amd-logical-groups-exceed-job-variants",
                            (
                                f"logical test groups={logical_total} exceed exact "
                                f"job variants={latest_job_variant_count}"
                            ),
                            relpath,
                        )
                    expected_percentage = (
                        round(logical_passing / logical_total * 100, 1)
                        if logical_total > 0
                        else None
                    )
                    declared_percentage = logical_counts.get("pass_percentage")
                    if (
                        expected_percentage is None
                        and declared_percentage is not None
                    ) or (
                        expected_percentage is not None
                        and not math.isclose(
                            _safe_float(declared_percentage, -1.0),
                            expected_percentage,
                            abs_tol=0.05,
                        )
                    ):
                        self.error(
                            "operations-amd-logical-group-percentage",
                            "logical test-group pass percentage disagrees with its counts",
                            relpath,
                        )
                elif logical_counts.get("build_number") is not None:
                    self.error(
                        "operations-amd-logical-group-unavailable-build",
                        "unavailable logical test-group counts must not claim a build",
                        relpath,
                    )
            current_catalog_rows = sum(
                _safe_int(_mapping(row).get("latest_build_number"))
                == latest_build_number
                for row in amd_health_catalog
            )
            if latest_build_number and current_catalog_rows != latest_count:
                self.error(
                    "operations-amd-latest-catalog-count",
                    (
                        f"latest build #{latest_build_number} has "
                        f"{current_catalog_rows} current catalog rows but summary "
                        f"reports {latest_count}"
                    ),
                    relpath,
                )

            latest_build = next(
                (
                    _mapping(row)
                    for row in amd_health_builds
                    if _safe_int(_mapping(row).get("build_number"))
                    == latest_build_number
                ),
                {},
            )
            for raw_build in amd_health_builds:
                build = _mapping(raw_build)
                state_counts = _mapping(build.get("state_counts"))
                state_total = sum(
                    _safe_int(state_counts.get(state))
                    for state in ("passed", "soft", "hard", "unknown")
                )
                observed = _safe_int(
                    build.get("observed") or build.get("observed_groups")
                )
                if (
                    "observed_job_variants" in build
                    and _safe_int(build.get("observed_job_variants")) != observed
                ):
                    self.error(
                        "operations-amd-build-job-variant-alias",
                        (
                            f"AMD build #{build.get('build_number')} job-variant "
                            "count disagrees with its legacy observed count"
                        ),
                        relpath,
                    )
                job_variant_state_counts = _mapping(
                    build.get("job_variant_state_counts")
                )
                if job_variant_state_counts and any(
                    _safe_int(job_variant_state_counts.get(state))
                    != _safe_int(state_counts.get(state))
                    for state in ("passed", "soft", "hard", "unknown")
                ):
                    self.error(
                        "operations-amd-build-job-variant-state-alias",
                        (
                            f"AMD build #{build.get('build_number')} job-variant "
                            "state counts disagree with legacy state counts"
                        ),
                        relpath,
                    )
                if observed != state_total:
                    self.error(
                        "operations-amd-build-state-count",
                        (
                            f"AMD build #{build.get('build_number')} reports "
                            f"{observed} observed variants but state counts sum to "
                            f"{state_total}"
                        ),
                        relpath,
                    )
            if latest_build:
                build_latest_counts = _mapping(latest_build.get("state_counts"))
                if any(
                    _safe_int(build_latest_counts.get(state))
                    != _safe_int(latest_counts.get(state))
                    for state in ("passed", "soft", "hard", "unknown")
                ):
                    self.error(
                        "operations-amd-latest-build-count",
                        "latest AMD build state counts do not match the summary",
                        relpath,
                    )

        definition_parity = _mapping(payload.get("definition_parity"))
        if definition_parity:
            parity_summary = _mapping(definition_parity.get("summary"))
            parity_matches = _rows(definition_parity.get("matches"))
            parity_inline_mirror_variants = _rows(
                definition_parity.get("inline_mirror_variants")
            )
            parity_additional_variants = _rows(
                definition_parity.get("additional_variants")
            )
            parity_amd_only = _rows(definition_parity.get("amd_only"))
            parity_upstream_only = _rows(definition_parity.get("nvidia_only"))
            parity_mirrors = _rows(definition_parity.get("mirrors"))
            expected_counts = {
                "matched": len(parity_matches),
                "direct_matches": len(parity_matches),
                "inline_mirror_variants": len(
                    parity_inline_mirror_variants
                ),
                "additional_variants": len(
                    parity_additional_variants
                ),
                "covered": (
                    len(parity_matches)
                    + len(parity_inline_mirror_variants)
                    + len(parity_additional_variants)
                ),
                "amd_only": len(parity_amd_only),
                "nvidia_only": len(parity_upstream_only),
                "mirrors": len(parity_mirrors),
                "command_twins": sum(
                    _mapping(row).get("match_method") == "command_twin"
                    for row in parity_matches
                ),
            }
            for key, expected in expected_counts.items():
                if _safe_int(parity_summary.get(key)) != expected:
                    self.error(
                        "definition-parity-count",
                        f"definition_parity.summary.{key}={parity_summary.get(key)} but rows imply {expected}",
                        relpath,
                    )
            # Identity families are a second, deliberately coarser
            # conservation layer above collision-safe AMD definition nodes.
            # Reconstruct them only from the family keys published on the
            # rows. Do not infer them from identity_key, definition IDs, or
            # total_amd_steps: those are separate contracts and a lossy family
            # normalizer must not be able to hide a dropped definition node.
            covered_family_rows = [
                *parity_matches,
                *parity_inline_mirror_variants,
                *parity_additional_variants,
            ]
            all_family_rows = [
                *covered_family_rows,
                *parity_amd_only,
            ]

            def published_family_keys(rows: list) -> tuple[set[str], int]:
                keys: set[str] = set()
                invalid = 0
                for raw_row in rows:
                    value = _mapping(raw_row).get("amd_identity_family_key")
                    if not isinstance(value, str) or not value.strip():
                        invalid += 1
                        continue
                    keys.add(value.strip())
                return keys, invalid

            covered_family_keys, invalid_covered_family_keys = (
                published_family_keys(covered_family_rows)
            )
            amd_only_member_family_keys, invalid_amd_only_family_keys = (
                published_family_keys(parity_amd_only)
            )
            all_family_keys = (
                covered_family_keys | amd_only_member_family_keys
            )
            invalid_family_keys = (
                invalid_covered_family_keys
                + invalid_amd_only_family_keys
            )
            if invalid_family_keys:
                self.error(
                    "definition-parity-identity-family-key",
                    (
                        f"{invalid_family_keys} AMD definition rows lack a "
                        "non-empty amd_identity_family_key"
                    ),
                    relpath,
                )

            partially_covered_family_keys = (
                covered_family_keys & amd_only_member_family_keys
            )
            exclusively_amd_only_family_keys = (
                amd_only_member_family_keys - covered_family_keys
            )
            expected_family_counts = {
                "amd_identity_families": len(all_family_keys),
                "covered_identity_families": len(covered_family_keys),
                "amd_only_identity_families": len(
                    exclusively_amd_only_family_keys
                ),
                "partially_covered_identity_families": len(
                    partially_covered_family_keys
                ),
                "identity_family_replica_rows": (
                    len(all_family_rows) - len(all_family_keys)
                ),
            }
            missing_family_summary_fields = (
                set(expected_family_counts) | {"identity_family_coverage_rate_pct"}
            ) - set(parity_summary)
            if missing_family_summary_fields:
                self.error(
                    "definition-parity-identity-family-schema",
                    (
                        "definition_parity.summary is missing identity-family "
                        f"fields {sorted(missing_family_summary_fields)}"
                    ),
                    relpath,
                )
            for key, expected in expected_family_counts.items():
                if _safe_int(parity_summary.get(key), -1) != expected:
                    self.error(
                        "definition-parity-identity-family-count",
                        (
                            f"definition_parity.summary.{key}="
                            f"{parity_summary.get(key)} but published "
                            f"amd_identity_family_key values imply {expected}"
                        ),
                        relpath,
                    )
            expected_family_coverage_rate = (
                round(
                    len(covered_family_keys) / len(all_family_keys) * 100,
                    1,
                )
                if all_family_keys
                else 0.0
            )
            if (
                abs(
                    _safe_float(
                        parity_summary.get("identity_family_coverage_rate_pct"),
                        -1.0,
                    )
                    - expected_family_coverage_rate
                )
                > 0.05
            ):
                self.error(
                    "definition-parity-identity-family-coverage",
                    (
                        "definition_parity.summary."
                        "identity_family_coverage_rate_pct="
                        f"{parity_summary.get('identity_family_coverage_rate_pct')} "
                        "but published amd_identity_family_key values imply "
                        f"{expected_family_coverage_rate}"
                    ),
                    relpath,
                )
            covered_plus_gaps = (
                expected_counts["covered"]
                + expected_counts["amd_only"]
            )
            if (
                _safe_int(parity_summary.get("total_amd_steps"))
                != covered_plus_gaps
            ):
                self.error(
                    "definition-parity-amd-total",
                    (
                        "definition_parity covered + AMD-only rows do not "
                        "equal total_amd_steps"
                    ),
                    relpath,
                )
            mirror_relationships = (
                "effective_command_duplicate",
                "same_hardware_command_variant",
                "hardware_variant",
            )
            expected_mirror_kinds = {
                relationship: sum(
                    _mapping(row).get("mirror_relationship")
                    == relationship
                    for row in parity_inline_mirror_variants
                )
                for relationship in mirror_relationships
            }
            published_mirror_kinds = _mapping(
                parity_summary.get("inline_mirror_variant_kinds")
            )
            if any(
                _safe_int(published_mirror_kinds.get(relationship))
                != expected
                for relationship, expected in expected_mirror_kinds.items()
            ) or sum(expected_mirror_kinds.values()) != len(
                parity_inline_mirror_variants
            ):
                self.error(
                    "definition-parity-mirror-subtypes",
                    (
                        "inline mirror subtype counts do not partition the "
                        "published mirror-linked variants"
                    ),
                    relpath,
                )
            upstream_definition_ids = [
                *(
                    str(_mapping(row).get("nvidia_definition_id") or "")
                    for row in parity_matches
                ),
                *(
                    str(_mapping(row).get("nvidia_definition_id") or "")
                    for row in parity_mirrors
                ),
                *(
                    str(_mapping(row).get("definition_id") or "")
                    for row in parity_upstream_only
                ),
            ]
            if (
                not all(upstream_definition_ids)
                or len(upstream_definition_ids)
                != _safe_int(parity_summary.get("total_nvidia_steps"))
                or len(set(upstream_definition_ids))
                != len(upstream_definition_ids)
            ):
                self.error(
                    "definition-parity-upstream-conservation",
                    (
                        "direct matches, inline mirrors, and upstream-only "
                        "rows do not uniquely partition upstream definitions"
                    ),
                    relpath,
                )
            amd_relationship_rows = [
                *parity_matches,
                *parity_inline_mirror_variants,
                *parity_additional_variants,
            ]
            logical_amd_ids = [
                *(
                    str(_mapping(row).get("amd_definition_id") or "")
                    for row in amd_relationship_rows
                ),
                *(
                    str(_mapping(row).get("definition_id") or "")
                    for row in parity_amd_only
                ),
            ]
            physical_amd_ids = [
                *(
                    str(definition_id or "")
                    for row in amd_relationship_rows
                    for definition_id in (
                        _mapping(row).get("amd_member_definition_ids")
                        or []
                    )
                ),
                *(
                    str(definition_id or "")
                    for row in parity_amd_only
                    for definition_id in (
                        _mapping(row).get("member_definition_ids")
                        or []
                    )
                ),
            ]
            if (
                not all(logical_amd_ids)
                or len(logical_amd_ids)
                != _safe_int(parity_summary.get("total_amd_steps"))
                or len(set(logical_amd_ids)) != len(logical_amd_ids)
            ):
                self.error(
                    "definition-parity-amd-logical-conservation",
                    (
                        "covered and AMD-only rows do not uniquely partition "
                        "logical AMD definition IDs"
                    ),
                    relpath,
                )
            if (
                not all(physical_amd_ids)
                or len(physical_amd_ids)
                != _safe_int(parity_summary.get("raw_amd_steps"))
                or len(set(physical_amd_ids)) != len(physical_amd_ids)
            ):
                self.error(
                    "definition-parity-amd-physical-conservation",
                    (
                        "logical AMD rows do not uniquely conserve all "
                        "physical member definition IDs"
                    ),
                    relpath,
                )
            invalid_inline_variants = [
                _mapping(row).get("amd_label")
                for row in parity_inline_mirror_variants
                if (
                    _mapping(row).get("match_method")
                    != "inline_mirror_variant"
                    or not _mapping(row).get("nvidia_label")
                    or not _mapping(row).get("nvidia_definition_id")
                )
            ]
            if invalid_inline_variants:
                self.error(
                    "definition-parity-inline-mirror",
                    (
                        f"{len(invalid_inline_variants)} inline mirror "
                        "variants lack their upstream relationship"
                    ),
                    relpath,
                )
            invalid_additional_variants = [
                _mapping(row).get("amd_label")
                for row in parity_additional_variants
                if (
                    _mapping(row).get("match_method")
                    != "additional_variant"
                    or not _mapping(row).get("nvidia_label")
                    or not _mapping(row).get("nvidia_definition_id")
                )
            ]
            if invalid_additional_variants:
                self.error(
                    "definition-parity-additional-variant",
                    (
                        f"{len(invalid_additional_variants)} additional "
                        "variants lack their upstream relationship"
                    ),
                    relpath,
                )
            source = _mapping(definition_parity.get("source"))
            commit_sha = str(source.get("commit_sha") or "")
            if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
                self.error(
                    "definition-parity-commit",
                    "definition_parity must identify one full vLLM commit SHA",
                    relpath,
                )
            invalid_twins = [
                _mapping(row).get("amd_label")
                for row in parity_matches
                if _mapping(row).get("match_method") == "command_twin"
                and (
                    _safe_float(_mapping(row).get("command_similarity")) < 0.999999
                    or _safe_float(_mapping(row).get("title_similarity")) < 0.65
                )
            ]
            if invalid_twins:
                self.error(
                    "definition-parity-twin",
                    f"{len(invalid_twins)} command twins violate the exact-command/title threshold",
                    relpath,
                )

        canonical_history = _mapping(
            _mapping(payload.get("nightly")).get("canonical_history")
        )
        nightly_builds = _rows(canonical_history.get("builds"))
        health_payload = self.load_json("data/vllm/ci/ci_health.json", {})
        health_amd = _mapping(_mapping(health_payload).get("amd"))
        latest_pipeline = _mapping(
            health_amd.get("latest_pipeline_build") or health_amd.get("latest_build")
        )
        if nightly_builds and latest_pipeline:
            operations_number = _safe_int(_mapping(nightly_builds[0]).get("number"))
            health_number = _safe_int(
                latest_pipeline.get("build_number") or latest_pipeline.get("number")
            )
            if operations_number != health_number:
                alignment = _mapping(canonical_history.get("head_alignment"))
                analytics_payload = self.load_json(
                    "data/vllm/ci/analytics.json", {}
                )
                analytics_build_numbers = {
                    _safe_int(
                        _mapping(row).get("number")
                        or _mapping(row).get("build_number"),
                        -1,
                    )
                    for row in _rows(
                        _mapping(_mapping(analytics_payload).get("ci")).get(
                            "builds"
                        )
                    )
                }
                analytics_build_numbers.discard(-1)
                expected_ahead = sorted(
                    (
                        number
                        for number in analytics_build_numbers
                        if number > health_number
                    ),
                    reverse=True,
                )
                nightly_numbers = {
                    _safe_int(_mapping(row).get("number"), -1)
                    for row in nightly_builds
                }
                proven_analytics_ahead = (
                    health_number > 0
                    and alignment.get("status")
                    == "analytics_ahead_of_ci_health"
                    and alignment.get("canonical_build_number")
                    == operations_number
                    and alignment.get("ci_health_build_number") == health_number
                    and alignment.get("analytics_ahead_build_numbers")
                    == expected_ahead
                    and bool(expected_ahead)
                    and operations_number == expected_ahead[0]
                    and health_number in nightly_numbers
                )
                if proven_analytics_ahead:
                    self.warning(
                        "operations-latest-nightly-ahead",
                        (
                            f"analytics observed AMD build #{operations_number} "
                            f"after ci_health stopped at #{health_number}; both "
                            "history rows remain published until core catches up"
                        ),
                        relpath,
                    )
                else:
                    self.error(
                        "operations-latest-nightly",
                        (
                            f"operations latest AMD nightly #{operations_number} "
                            "does not match ci_health pipeline build "
                            f"#{health_number}"
                        ),
                        relpath,
                    )

        reliability = _mapping(payload.get("reliability"))
        if reliability.get("hardware_scope") != "amd_mi_gpu" or reliability.get("job_scope") != "amd_gpu":
            self.error("operations-reliability-hardware-identity", "Reliability aggregates must identify AMD MI GPU jobs exclusively", relpath)
        if reliability.get("source_pipeline") != "ci":
            self.error(
                "operations-reliability-source-pipeline",
                (
                    "Canonical operations_v2.reliability must publish "
                    f"source_pipeline='ci', found {reliability.get('source_pipeline')!r}"
                ),
                relpath,
            )
        if reliability.get("available") is not True:
            self.error(
                "operations-reliability-unavailable",
                "AMD MI reliability must fail closed until a strict ci all-main cohort is present",
                relpath,
            )
        if "amd_reliability" in payload:
            self.error(
                "operations-amd-historical-reliability",
                "AMD historical reliability must not be published; AMD is the latest gating signal only",
                relpath,
            )
        cohort = _mapping(reliability.get("cohort"))
        if cohort.get("id") != "main":
            self.error(
                "operations-reliability-cohort",
                "Reliability must identify the all-main cohort separately from nightlies",
                relpath,
            )
        composition = _mapping(cohort.get("composition"))
        cohort_builds = _safe_int(composition.get("all_main_builds") or cohort.get("build_count"))
        cohort_nightlies = _safe_int(
            composition.get("canonical_nightlies")
            or cohort.get("canonical_nightly_build_count")
        )
        cohort_other_main = _safe_int(
            composition.get("other_main_builds")
            or cohort.get("other_main_build_count")
            or cohort.get("non_nightly_main_build_count")
        )
        if cohort_builds != cohort_nightlies + cohort_other_main:
            self.error(
                "operations-reliability-cohort-composition",
                (
                    f"all-main builds={cohort_builds} but canonical nightlies + other main "
                    f"builds={cohort_nightlies + cohort_other_main}"
                ),
                relpath,
            )
        main_ci = _mapping(payload.get("main_ci"))
        if main_ci.get("available") is True and (
            _safe_int(_mapping(main_ci.get("summary")).get("builds"))
            != len(_rows(main_ci.get("builds")))
            or _safe_int(_mapping(main_ci.get("cohort")).get("build_count")) != cohort_builds
        ):
            self.error(
                "operations-main-ci-cohort",
                "main_ci must summarize every build of the same all-main cohort as reliability",
                relpath,
            )

        nightly = _mapping(payload.get("nightly"))
        canonical = _mapping(nightly.get("canonical_history")) or next(
            (
                row for row in _rows(nightly.get("pipelines"))
                if isinstance(row, dict) and row.get("pipeline") == "ci"
            ),
            {},
        )
        canonical_rows = _rows(canonical.get("builds"))
        if amd_latest_logical_counts.get("available") is True:
            logical_build_number = _safe_int(
                amd_latest_logical_counts.get("build_number")
            )
            logical_nightly = next(
                (
                    _mapping(row)
                    for row in canonical_rows
                    if _safe_int(_mapping(row).get("number"))
                    == logical_build_number
                ),
                {},
            )
            if not logical_nightly:
                self.error(
                    "operations-amd-logical-group-nightly-missing",
                    (
                        f"logical test-group build #{logical_build_number} is absent "
                        "from canonical AMD nightly history"
                    ),
                    relpath,
                )
            else:
                logical_nightly_fields = {
                    "unique_test_groups": "total",
                    "test_groups_passing_or": "passing",
                    "test_groups_passing_all": "passing_all",
                    "test_groups_partial": "partial",
                }
                if any(
                    _safe_int(logical_nightly.get(nightly_field), -1)
                    != _safe_int(
                        amd_latest_logical_counts.get(logical_field), -1
                    )
                    for nightly_field, logical_field
                    in logical_nightly_fields.items()
                ):
                    self.error(
                        "operations-amd-logical-group-nightly-counts",
                        (
                            "logical test-group summary disagrees with the same "
                            "canonical AMD nightly build"
                        ),
                        relpath,
                    )
        expected_nightlies = min(30, _safe_int(canonical.get("builds_available")))
        if len(canonical_rows) != expected_nightlies:
            self.error(
                "operations-nightly-retention",
                f"canonical AMD history retains {len(canonical_rows)} builds, expected {expected_nightlies}",
                relpath,
            )
        pipelines = _rows(nightly.get("pipelines"))
        if (
            canonical.get("pipeline") != "ci"
            or canonical.get("cohort_id") != "ci-amd"
            or canonical.get("hardware_scope") != "amd_mi_gpu"
            or nightly.get("hardware_scope") != "amd_mi_gpu"
            or len(pipelines) != 1
            or _mapping(pipelines[0]).get("cohort_id") != "ci-amd"
            or any(key in nightly for key in ("upstream", "upstream_parity"))
        ):
            self.error(
                "operations-upstream-parity-scope",
                "Current nightly history must contain only the AMD MI CI runtime cohort",
                relpath,
            )
        if "branch=main" not in str((reliability.get("denominator") or {}).get("unit") or ""):
            self.error(
                "operations-reliability-denominator",
                "Reliability denominator must explicitly describe ci branch=main observations",
                relpath,
            )
        cohort_provenance = _mapping(cohort.get("provenance"))
        source_cohort = _mapping(cohort_provenance.get("cohort"))
        if source_cohort.get("pipeline") != "ci" or cohort_provenance.get("fallback"):
            self.error(
                "operations-reliability-cohort-source",
                "Canonical reliability must be backed by the strict ci all-main collector cohort",
                relpath,
            )

        catalog = _rows(reliability.get("group_catalog"))
        catalog_by_id = {
            row.get("id"): row
            for row in catalog
            if isinstance(row, dict) and row.get("id")
        }
        candidates = _rows(reliability.get("flaky_candidates"))
        cohort_build_numbers = {
            _safe_int(number, -1)
            for number in _rows(cohort.get("build_numbers"))
            if _safe_int(number, -1) > 0
        }
        if reliability.get("available") is True and len(cohort_build_numbers) != cohort_builds:
            self.error(
                "operations-reliability-cohort-build-numbers",
                (
                    f"cohort declares {cohort_builds} builds but publishes "
                    f"{len(cohort_build_numbers)} unique build-number foreign keys"
                ),
                relpath,
            )
        observations = 0
        linked_observations = 0
        denominator_observations = 0
        for raw_group in catalog:
            group = _mapping(raw_group)
            rows = _rows(group.get("observations"))
            from vllm.pipelines import is_amd_ci_job
            if not is_mi_hardware(group.get("hardware")) or any(not is_amd_ci_job({"queue": queue}) for queue in _rows(group.get("queues"))):
                self.error("operations-reliability-hardware-identity", f"{group.get('name')}: reliability includes a non-MI hardware or queue", relpath)
            if group.get("source_pipeline") != "ci":
                self.error(
                    "operations-reliability-group-source",
                    f"{group.get('name')}: group source_pipeline is not ci",
                    relpath,
                )
            wrong_source_rows = [
                row for row in rows
                if not isinstance(row, dict)
                or row.get("source_pipeline") != "ci"
                or _safe_int(row.get("build_number"), -1) not in cohort_build_numbers
                or not _buildkite_url_matches(
                    row.get("build_url"), "ci", row.get("build_number")
                )
                or not _buildkite_url_matches(
                    row.get("job_url"), "ci", row.get("build_number"), require_job=True
                )
                or (
                    row.get("step_url")
                    and not _buildkite_url_matches(
                        row.get("step_url"), "ci", row.get("build_number"), require_job=True
                    )
                )
            ]
            if wrong_source_rows:
                self.error(
                    "operations-reliability-observation-source",
                    f"{group.get('name')}: {len(wrong_source_rows)} retained observations are not upstream ci evidence",
                    relpath,
                )
            observations += len(rows)
            linked_observations += sum(
                bool(row.get("job_url")) for row in rows if isinstance(row, dict)
            )
            runs = _safe_int(group.get("runs"))
            denominator_observations += runs
            retained = _safe_int(group.get("retained_observation_count"))
            if len(rows) != retained or retained > runs:
                self.error(
                    "operations-reliability-evidence-count",
                    f"{group.get('name')}: runs={runs}, retained={retained}, rows={len(rows)}",
                    relpath,
                )
            group_ids = group.get("group_ids") or []
            if not group.get("id") or group.get("id") not in group_ids:
                self.error(
                    "operations-reliability-group-identity",
                    f"{group.get('name')}: strict id is absent from aggregate group_ids",
                    relpath,
                )
            if "hardware" not in group or "queues" not in group:
                self.error(
                    "operations-reliability-hardware-identity",
                    f"{group.get('name')}: hardware/queue identity is missing",
                    relpath,
                )
            if group.get("median_dur") is not None and group.get("max_dur") is None:
                self.error(
                    "operations-reliability-max-duration",
                    f"{group.get('name')}: median duration is published without a maximum",
                    relpath,
                )
        expected_denominator = _safe_int(
            _mapping(reliability.get("denominator")).get("observations")
        )
        if denominator_observations != expected_denominator:
            self.error(
                "operations-reliability-denominator-sum",
                f"catalog runs={denominator_observations} but denominator observations={expected_denominator}",
                relpath,
            )
        for raw_candidate in candidates:
            candidate = _mapping(raw_candidate)
            if candidate.get("source_pipeline") != "ci":
                self.error(
                    "operations-flaky-candidate-source",
                    f"{candidate.get('name')}: flaky candidate source_pipeline is not ci",
                    relpath,
                )
            evidence_ref = candidate.get("evidence_ref") or candidate.get("id")
            if evidence_ref not in catalog_by_id:
                self.error(
                    "operations-reliability-evidence-ref",
                    f"{candidate.get('name')}: missing catalog evidence reference {evidence_ref!r}",
                    relpath,
                )
            if candidate.get("evidence_type") != "mixed_outcome_history":
                self.error(
                    "operations-reliability-evidence-type",
                    f"{candidate.get('name')}: missing mixed_outcome_history classification",
                    relpath,
                )
        if observations and linked_observations != observations:
            self.error(
                "operations-reliability-missing-links",
                f"{observations - linked_observations} of {observations} retained observations lack an exact job URL",
                relpath,
            )

        retry = _mapping(reliability.get("retry_analysis"))
        retry_summary = _mapping(retry.get("summary"))
        retry_attempts = _rows(retry.get("retry_attempts"))
        recoveries = _rows(retry.get("failed_then_passed_recoveries"))
        if _safe_int(retry_summary.get("retry_attempt_count")) != len(retry_attempts):
            self.error(
                "operations-retry-attempt-count",
                (
                    f"retry summary={retry_summary.get('retry_attempt_count')} but "
                    f"{len(retry_attempts)} attempt rows are published"
                ),
                relpath,
            )
        if _safe_int(retry_summary.get("failed_then_passed_recovery_count")) != len(recoveries):
            self.error(
                "operations-retry-recovery-count",
                (
                    f"recovery summary={retry_summary.get('failed_then_passed_recovery_count')} but "
                    f"{len(recoveries)} chains are published"
                ),
                relpath,
            )
        missing_retry_urls = sum(
            not isinstance(row, dict) or not (row.get("job_url") or row.get("url"))
            for row in retry_attempts
        )
        missing_recovery_urls = sum(
            not isinstance(row, dict) or not (row.get("failed_url") and row.get("passed_url"))
            for row in recoveries
        )
        if missing_retry_urls or missing_recovery_urls:
            self.error(
                "operations-retry-links",
                (
                    f"{missing_retry_urls} retry attempts and {missing_recovery_urls} recovered chains "
                    "lack exact retained URLs"
                ),
                relpath,
            )
        wrong_retry_sources = sum(
            not isinstance(row, dict)
            or row.get("source_pipeline") != "ci"
            or _safe_int(row.get("build_number"), -1) not in cohort_build_numbers
            or not _buildkite_url_matches(
                row.get("job_url") or row.get("url"),
                "ci",
                row.get("build_number"),
                require_job=True,
            )
            for row in retry_attempts
        )
        wrong_recovery_sources = sum(
            not isinstance(row, dict)
            or row.get("source_pipeline") != "ci"
            or _safe_int(row.get("build_number"), -1) not in cohort_build_numbers
            or not _buildkite_url_matches(
                row.get("failed_url"), "ci", row.get("build_number"), require_job=True
            )
            or not _buildkite_url_matches(
                row.get("passed_url"), "ci", row.get("build_number"), require_job=True
            )
            for row in recoveries
        )
        if wrong_retry_sources or wrong_recovery_sources:
            self.error(
                "operations-retry-source",
                (
                    f"{wrong_retry_sources} retry attempts and {wrong_recovery_sources} recoveries "
                    "are not exact upstream ci evidence"
                ),
                relpath,
            )

        queue_block = _mapping(payload.get("queue"))
        queue_provenance = _mapping(queue_block.get("provenance"))
        omni_provenance = _mapping(_mapping(payload.get("omni")).get("provenance"))
        expected_source_paths = {
            "queue history": _mapping(queue_provenance.get("source_paths")).get("history"),
            "Omni aggregates": _mapping(omni_provenance.get("source_paths")).get("queue_aggregates"),
        }
        required_source_paths = {
            "queue history": "queue_timeseries.jsonl",
            "Omni aggregates": "queue_timeseries.jsonl",
        }
        mismatched_paths = {
            label: (expected_source_paths.get(label), expected)
            for label, expected in required_source_paths.items()
            if expected_source_paths.get(label) != expected
        }
        if mismatched_paths:
            self.error(
                "operations-aggregate-provenance",
                f"Published aggregate source paths are incomplete or incorrect: {mismatched_paths}",
                relpath,
            )

        queue_history = _rows(queue_block.get("history"))
        if len(queue_history) < 2:
            self.error(
                "operations-queue-history",
                "Queue history must retain more than the current snapshot",
                relpath,
            )
        if "mi355b" in json.dumps(payload, sort_keys=True).lower():
            self.error(
                "operations-retired-mi355b",
                "Operations snapshot still contains retired amd_mi355B queues",
                relpath,
            )

        if _mapping(payload.get("amd_agent_health")).get("pipelines") != ["ci"]:
            self.error(
                "operations-agent-health-pipeline-scope",
                "Current Operations agent health must contain only the ci pipeline, including retained fallback evidence",
                relpath,
            )
        agent_health = _mapping(payload.get("amd_agent_health"))
        agent_scope = _mapping(_mapping(agent_health.get("retention")).get("pipeline_scope"))
        if (agent_health.get("branches") != ["main"] or type(agent_scope.get("version")) is not int
                or agent_scope.get("version") != 3 or agent_scope.get("branch") != "main"):
            self.error(
                "operations-agent-health-main-scope",
                "Current Operations agent health must prove the ci/main build-creation cohort, including retained fallback evidence",
                relpath,
            )
        self.audit_agent_health(payload, relpath)
        self.audit_agent_health_started_coverage(_mapping(payload.get("amd_agent_health")), relpath)

        for retired in ("gating", "trajectory", "comparison_retry_evidence"):
            if retired in payload:
                self.error("operations-retired-view", f"Operations still publishes retired {retired} view data", relpath)
        self.audit_current_source_parity(_mapping(payload.get("test_group_parity")), relpath)
        self.audit_current_nightly_latency(
            _mapping(payload.get("latency")), relpath, require_source_families=True
        )
        current_path = self.root / "data/vllm/ci/test_group_parity.json"
        if current_path.exists():
            current = _mapping(self.load_json(self.rel(current_path), {}))
            embedded = _mapping(payload.get("test_group_parity"))
            if any(embedded.get(key) != current.get(key) for key in ("source", "summary", "rocm_inventory")):
                self.error("operations-current-parity-projection", "Operations coverage must use the exact current main source inventory and counts", relpath)
        analytics_path = self.root / "data/vllm/ci/analytics.json"
        if analytics_path.exists():
            analytics = _mapping(self.load_json(self.rel(analytics_path), {}))
            current_latency = _mapping(_mapping(analytics.get("ci")).get("current_nightly_latency"))
            normalized_current = self._normalize_current_latency_evidence(current_latency, relpath)
            normalized_embedded = self._normalize_current_latency_evidence(_mapping(payload.get("latency")), relpath)
            if current_latency and normalized_current != normalized_embedded:
                self.error("operations-current-latency-projection", "Operations timing must use the exact current main nightly cohort", relpath)

        self.report.metrics["operations_v2"] = {
            "amd_latest_job_variants": _safe_int(
                amd_health_summary.get("latest_job_variant_count")
                or amd_health_summary.get("latest_group_count")
            ),
            "amd_retained_job_variants": len(amd_health_catalog),
            "amd_latest_test_groups": _safe_int(
                _mapping(
                    amd_health_summary.get("latest_test_group_counts")
                ).get("total")
            ),
            "mixed_outcome_candidates": len(candidates),
            "reliability_groups": len(catalog),
            "reliability_observations": observations,
            "linked_reliability_observations": linked_observations,
            "queue_history_snapshots": len(queue_history),
            "canonical_nightlies": len(canonical_rows),
            "all_main_builds": cohort_builds,
            "all_main_nightlies": cohort_nightlies,
            "other_main_builds": cohort_other_main,
            "retry_attempts": len(retry_attempts),
            "retry_recoveries": len(recoveries),
            "source_age_hours": source_ages,
            "result_age_hours": result_ages,
        }

    def _normalize_current_latency_evidence(self, latency: dict, relpath: str) -> dict | None:
        """Expand lossless public job vectors before checking timing evidence."""
        import math
        from vllm.ci.nightly_latency import JOB_COLUMNS

        columns = JOB_COLUMNS

        def invalid(message: str) -> None:
            self.error("latency-job-representation", message, relpath)

        columnar = "job_columns" in latency
        if columnar and latency["job_columns"] != list(columns):
            invalid("Latency job columns must use the exact ordered nine-field evidence schema")
            return None
        if not isinstance(latency.get("rows", []), list):
            invalid("Latency workload rows must be an array")
            return None
        normalized = {key: value for key, value in latency.items() if key != "job_columns"}
        normalized_rows = []
        for raw_row in _rows(latency.get("rows")):
            if not isinstance(raw_row, dict):
                invalid("Latency workload rows must be objects")
                return None
            row = dict(raw_row)
            if set(row) - {"id", "label", "amd"}:
                invalid("MI latency workloads must not contain a CUDA comparison or legacy fields")
                return None
            for side in ("amd",):
                if not isinstance(row.get(side), dict) or not isinstance(
                    row[side].get("samples"), list
                ):
                    invalid("Latency platform evidence must contain an exact sample array")
                    return None
                block = dict(row[side])
                samples = []
                for raw_sample in _rows(block.get("samples")):
                    if not isinstance(raw_sample, dict):
                        invalid("Latency samples must be objects")
                        return None
                    sample = dict(raw_sample)
                    if not isinstance(sample.get("jobs"), list):
                        invalid("Latency sample jobs must be an array of exact job evidence")
                        return None
                    jobs = []
                    for raw_job in sample["jobs"]:
                        if columnar:
                            if not isinstance(raw_job, list) or len(raw_job) != len(columns):
                                invalid(
                                    "Latency job vectors must contain exactly nine ordered values"
                                )
                                return None
                            job = dict(zip(columns, raw_job))
                        elif isinstance(raw_job, dict):
                            job = dict(raw_job)
                        else:
                            invalid(
                                "Latency jobs require dictionaries unless exact job columns are declared"
                            )
                            return None
                        if any(not isinstance(job.get(key), str) for key in columns[:-1]):
                            invalid(
                                "Latency job identifiers, links, routing, labels and dates must be strings"
                            )
                            return None
                        duration = job.get("duration_mins")
                        try:
                            valid_duration = (
                                type(duration) in (int, float)
                                and math.isfinite(duration)
                                and duration >= 0
                            )
                        except OverflowError:
                            valid_duration = False
                        if not valid_duration:
                            invalid("Latency job duration must be a finite nonnegative number")
                            return None
                        jobs.append(job)
                    sample["jobs"] = jobs
                    samples.append(sample)
                block["samples"] = samples
                row[side] = block
            normalized_rows.append(row)
        normalized["rows"] = normalized_rows
        return normalized

    def audit_current_nightly_latency(
        self, latency: dict, relpath: str, *, source_builds: list | None = None,
        require_source_families: bool = False,
    ) -> None:
        """Reconstruct medians from exact jobs in one fixed latest-five cohort."""
        from statistics import median
        from vllm.pipelines import is_amd_ci_job

        normalized = self._normalize_current_latency_evidence(latency, relpath)
        if normalized is None:
            return
        latency = normalized

        def fail(code: str, message: str) -> None:
            self.error(f"latency-{code}", message, relpath)

        if (
            require_source_families
            and latency.get("available") is True
            and latency.get("source_identity_basis") != "commit_pinned_amd_definition_family"
        ):
            fail("source-family", "Current latency requires commit-pinned AMD definition families")

        if (
            latency.get("schema_version") != 2
            or latency.get("source_pipeline") != "ci"
            or latency.get("job_scope") != "amd_gpu"
            or latency.get("hardware_scope") != "amd_mi_gpu"
            or latency.get("branch") != "main"
            or latency.get("build_limit") != 5
            or latency.get("statistic") != "median_of_per_nightly_group_wall_minutes"
            or latency.get("duration_basis") != "maximum_parallel_shard_wall_minutes"
        ):
            fail(
                "source-contract",
                "Latency must use the fixed five completed main-ci nightly wall-duration contract",
            )
        cohort = _mapping(latency.get("cohort"))
        nightlies = _rows(cohort.get("nightlies"))
        numbers = [_safe_int(_mapping(row).get("number"), -1) for row in nightlies]
        if (
            len(numbers) > 5
            or len(set(numbers)) != len(numbers)
            or any(number <= 0 for number in numbers)
            or cohort.get("build_count") != len(numbers)
        ):
            fail(
                "cohort-count",
                "Latency cohort must contain at most five unique current nightly build numbers",
            )
        ordered = sorted(
            nightlies,
            key=lambda row: (
                str(_mapping(row).get("created_at") or ""),
                _safe_int(_mapping(row).get("number")),
            ),
            reverse=True,
        )
        if nightlies != ordered:
            fail("cohort-order", "Latency nightly cohort must be newest first")
        by_number = {_safe_int(_mapping(row).get("number")): _mapping(row) for row in nightlies}
        for nightly in nightlies:
            row = _mapping(nightly)
            start, end = (
                _parse_timestamp(row.get("created_at")),
                _parse_timestamp(row.get("finished_at")),
            )
            if (
                start is None
                or end is None
                or end < start
                or not _buildkite_url_matches(row.get("web_url"), "ci", row.get("number"))
            ):
                fail(
                    "cohort-provenance",
                    "Latency nightly must identify an exact ci build and valid completed UTC interval",
                )

        def interval(rows: list) -> dict:
            starts = [
                row.get("created_at")
                for row in rows
                if isinstance(row, dict)
                and isinstance(row.get("created_at"), str)
                and row.get("created_at")
            ]
            ends = [
                row.get("finished_at")
                for row in rows
                if isinstance(row, dict)
                and isinstance(row.get("finished_at"), str)
                and row.get("finished_at")
            ]
            return {"start": min(starts) if starts else None, "end": max(ends) if ends else None}

        if latency.get("interval") != interval(nightlies):
            fail(
                "cohort-interval",
                "Latency interval does not reconcile with its retained nightly dates",
            )
        rows = _rows(latency.get("rows"))
        clock = _parse_timestamp(latency.get("generated_at"))
        if latency.get("available") is not True:
            if (
                rows
                or not isinstance(latency.get("unavailable_reason"), str)
                or not latency.get("unavailable_reason")
            ):
                fail(
                    "unavailable",
                    "Unavailable latency must publish an explicit reason and no samples",
                )
            return
        if not rows or latency.get("unavailable_reason") is not None:
            fail(
                "available",
                "Available latency must publish timed AMD workloads without an unavailable reason",
            )
        source_family_keys: dict[int, dict[str, str]] = {}
        if source_builds is not None:
            from vllm.pipelines import UPSTREAM_NIGHTLY_NAME_PATTERN

            eligible = {
                _safe_int(_mapping(build).get("number")): _mapping(build)
                for build in source_builds
                if _mapping(build).get("branch") == "main"
                and any(is_amd_ci_job(job) for job in _rows(_mapping(build).get("jobs")))
                and _mapping(build).get("source_state", _mapping(build).get("state")) in {"passed", "failed"}
                and _parse_timestamp(_mapping(build).get("created_at")) is not None
                and _parse_timestamp(_mapping(build).get("finished_at")) is not None
                and clock is not None
                and _parse_timestamp(_mapping(build).get("created_at")) <= _parse_timestamp(_mapping(build).get("finished_at")) <= clock
                and re.search(
                    UPSTREAM_NIGHTLY_NAME_PATTERN, str(_mapping(build).get("message") or ""), re.I
                )
                and _buildkite_url_matches(
                    _mapping(build).get("web_url"), "ci", _mapping(build).get("number")
                )
            }
            latest_five = sorted(
                eligible.values(),
                key=lambda row: (str(row.get("created_at") or ""), _safe_int(row.get("number"))),
                reverse=True,
            )[:5]
            if numbers != [_safe_int(row.get("number")) for row in latest_five]:
                fail(
                    "global-cohort",
                    "Latency must select the latest five completed main-ci nightlies before inspecting any workload",
                )
            if require_source_families:
                from vllm.ci.runtime_families import validate_build_source_families

                for number in numbers:
                    source_build = eligible.get(number, {})
                    try:
                        if not FULL_COMMIT_SHA_RE.fullmatch(
                            str(source_build.get("source_definition_tree_sha") or "")
                        ):
                            raise ValueError("Missing exact definition tree")
                        source_family_keys[number] = validate_build_source_families(source_build)
                    except ValueError:
                        fail(
                            "source-family",
                            f"#{number}: timing source lacks valid exact-commit definition family evidence",
                        )
        newest = _parse_timestamp(_mapping(nightlies[0]).get("created_at")) if nightlies else None
        if (
            clock is None
            or newest is None
            or not 0 <= (clock - newest).total_seconds() <= 48 * 3600
        ):
            fail(
                "cohort-freshness",
                "Available latency must use a completed nightly created within the last 48 hours",
            )
        seen_ids = set()
        for raw_row in rows:
            row = _mapping(raw_row)
            identity = row.get("id")
            if not isinstance(identity, str) or not identity or identity in seen_ids:
                fail("group-identity", "Latency rows require unique logical workload identities")
            seen_ids.add(str(identity))
            medians = {}
            for side, predicate in (("amd", is_amd_ci_job),):
                block = _mapping(row.get(side))
                samples = _rows(block.get("samples"))
                sample_numbers = [
                    _safe_int(_mapping(sample).get("build_number"), -1) for sample in samples
                ]
                if (
                    block.get("source_pipeline") != "ci"
                    or block.get("job_scope") != "amd_gpu"
                    or block.get("hardware_scope") != "amd_mi_gpu"
                    or block.get("sample_count") != len(samples)
                    or len(samples) > 5
                    or len(set(sample_numbers)) != len(samples)
                ):
                    fail(
                        "sample-count",
                        f"{identity}/{side}: samples must be unique nightlies with exact counts",
                    )
                if block.get("interval") != interval(samples):
                    fail(
                        "sample-interval",
                        f"{identity}/{side}: sample date interval does not reconcile",
                    )
                durations = []
                for raw_sample in samples:
                    sample = _mapping(raw_sample)
                    number = _safe_int(sample.get("build_number"), -1)
                    nightly = by_number.get(number, {})
                    if (
                        not nightly
                        or any(
                            sample.get(key) != nightly.get(key)
                            for key in ("created_at", "finished_at")
                        )
                        or sample.get("build_url") != nightly.get("web_url")
                    ):
                        fail(
                            "sample-cohort",
                            f"{identity}/{side}: sample backfills or misidentifies the fixed nightly cohort",
                        )
                    jobs = _rows(sample.get("jobs"))
                    source_jobs = None
                    if source_builds is not None:
                        source_build = next((_mapping(build) for build in source_builds if _mapping(build).get("number") == number), {})
                        source_jobs = {
                            str(job.get("job_id") or job.get("id") or ""): job
                            for job in _rows(source_build.get("jobs"))
                            if isinstance(job, dict) and not job.get("retried_in_job_id") and is_amd_ci_job(job)
                        }
                    job_durations = []
                    job_ids = set()
                    for raw_job in jobs:
                        job = _mapping(raw_job)
                        started, finished = (
                            _parse_timestamp(job.get("started_at")),
                            _parse_timestamp(job.get("finished_at")),
                        )
                        duration = _safe_float(job.get("duration_mins"), -1)
                        job_id = str(job.get("job_id") or "")
                        build_url = str(sample.get("build_url") or "")
                        exact_urls = {
                            f"{build_url}#{job_id}",
                            f"{build_url}/steps/canvas?jid={job_id}&tab=output",
                        }
                        exact_job_link = _buildkite_url_matches(
                            job.get("url"), "ci", number, require_job=True
                        ) or (
                            job.get("url") == f"{build_url}#{job_id}"
                            and _buildkite_url_matches(build_url, "ci", number)
                        )
                        if (
                            not job_id
                            or job_id in job_ids
                            or job.get("url") not in exact_urls
                            or not exact_job_link
                        ):
                            fail(
                                "job-link",
                                f"{identity}/{side}: timing needs exact unique ci job links",
                            )
                        job_ids.add(job_id)
                        if source_jobs is not None and job_id not in source_jobs:
                            fail("hardware-scope", f"{identity}/{side}: timing job is absent from the exact eligible MI source roster")
                        if source_jobs is not None and job_id in source_jobs:
                            from vllm.ci.analyzer import _extract_hardware
                            from vllm.constants import amd_gpu_hardware

                            original = source_jobs[job_id]
                            queue = original.get("q") or original.get("queue") or ""
                            expected_job = {
                                "step_id": str(original.get("step_id") or ""),
                                "url": original.get("url"),
                                "queue": queue,
                                "hardware": amd_gpu_hardware(queue).lower() or _extract_hardware(
                                    str(original.get("raw_name") or original.get("name") or "")
                                ),
                                "raw_name": str(original.get("raw_name") or original.get("name") or ""),
                                "started_at": original.get("started_at"),
                                "finished_at": original.get("finished_at"),
                            }
                            if any(job.get(key) != value for key, value in expected_job.items()):
                                fail(
                                    "job-source",
                                    f"{identity}/{side}: timing changed the exact source job's routing, identity, label or timestamps",
                                )
                            if require_source_families and source_family_keys.get(number, {}).get(job_id) != identity:
                                fail(
                                    "source-family",
                                    f"{identity}/{side}: timing job belongs to a different pinned source definition family",
                                )
                        if not predicate(
                            {
                                "raw_name": job.get("raw_name"),
                                "queue": job.get("queue"),
                                "hardware": job.get("hardware"),
                            }
                        ):
                            fail(
                                "hardware-scope",
                                f"{identity}/{side}: timing includes a job outside this GPU platform",
                            )
                        if (
                            started is None
                            or finished is None
                            or finished < started
                            or duration < 0
                            or not math.isclose(
                                duration, (finished - started).total_seconds() / 60, abs_tol=0.0001
                            )
                        ):
                            fail(
                                "job-duration",
                                f"{identity}/{side}: wall minutes disagree with exact job timestamps",
                            )
                        build_started, build_finished = (
                            _parse_timestamp(nightly.get("created_at")),
                            _parse_timestamp(nightly.get("finished_at")),
                        )
                        if (
                            started is not None
                            and finished is not None
                            and build_started is not None
                            and build_finished is not None
                            and not build_started <= started <= finished <= build_finished
                        ):
                            fail(
                                "job-interval",
                                f"{identity}/{side}: timed job lies outside its exact completed nightly",
                            )
                        job_durations.append(duration)
                    duration = _safe_float(sample.get("duration_mins"), -1)
                    if not job_durations or not math.isclose(
                        duration, max(job_durations), abs_tol=0.0001
                    ):
                        fail(
                            "shard-wall",
                            f"{identity}/{side}: each nightly must contribute maximum shard wall minutes once",
                        )
                    durations.append(duration)
                expected = round(median(durations), 4) if durations else None
                actual = block.get("median_duration_mins")
                if (expected is None and actual is not None) or (
                    expected is not None
                    and not math.isclose(_safe_float(actual, -1), expected, abs_tol=0.0001)
                ):
                    fail(
                        "median",
                        f"{identity}/{side}: median does not reconcile with this cohort's samples",
                    )
                medians[side] = expected
            if medians["amd"] is None:
                fail(
                    "median",
                    f"{identity}: MI workloads must have timed current cohort samples",
                )
        self.report.metrics["current_nightly_latency"] = {
            "build_count": len(nightlies),
            "groups": len(rows),
            "source_pipeline": "ci",
        }

    def audit_current_source_parity(self, parity: dict, relpath: str) -> None:
        """Reconcile current main logical coverage and source-flag gate counts."""
        from collections import Counter

        source = _mapping(parity.get("source"))
        commit = str(source.get("current_definition_commit_sha") or "")
        if (
            source.get("pipeline") != "ci"
            or source.get("hardware_scope") != "amd_mi_gpu"
            or source.get("upstream_scope") != "cuda_gpu_configuration_benchmark"
            or not FULL_COMMIT_SHA_RE.fullmatch(commit)
            or source.get("main_commit") != commit
        ):
            self.error(
                "current-parity-source",
                "Current parity must identify one immutable main-ci definition commit",
                relpath,
            )
        summary = _mapping(parity.get("summary"))
        configured, missing, unsupported = (
            _safe_int(summary.get(key), -1)
            for key in ("main_complete_groups", "main_missing_groups", "unsupported_groups")
        )
        applicable, total = (
            _safe_int(summary.get(key), -1)
            for key in ("applicable_groups", "upstream_logical_groups")
        )
        required, optional, soft = (
            _safe_int(summary.get(key), -1)
            for key in (
                "main_required_groups",
                "main_optional_only_groups",
                "main_soft_fail_only_groups",
            )
        )
        if (
            min(configured, missing, unsupported, applicable, total, required, optional, soft) < 0
            or configured + missing != applicable
            or applicable + unsupported != total
            or required + optional + soft != configured
        ):
            self.error(
                "current-parity-counts",
                "Configured, applicable, missing and source-flag gate counts do not reconcile",
                relpath,
            )
        for rate_field, numerator in (
            ("main_applicable_rate_pct", configured),
            ("main_required_rate_pct", required),
        ):
            expected = round(numerator / applicable * 100, 1) if applicable > 0 else 0.0
            if not math.isclose(_safe_float(summary.get(rate_field), -1), expected, abs_tol=0.05):
                self.error(
                    "current-parity-rate",
                    f"{rate_field} disagrees with logical applicable denominator",
                    relpath,
                )
        rows = _rows(parity.get("groups"))
        retention = _mapping(parity.get("publication_retention"))
        if retention.get("complete_relative_to_source") is not False:
            counts = Counter(str(_mapping(row).get("state")) for row in rows)
            gates = Counter(str(_mapping(row).get("gate_kind")) for row in rows)
            if (
                len(rows) != total
                or any(
                    counts[key] != value
                    for key, value in (
                        ("existing", configured),
                        ("action", missing),
                        ("unsupported", unsupported),
                    )
                )
                or any(
                    gates[key] != value
                    for key, value in (
                        ("required", required),
                        ("optional", optional),
                        ("soft_fail", soft),
                    )
                )
            ):
                self.error(
                    "current-parity-rows",
                    "Current logical workload rows do not reconcile with source coverage counts",
                    relpath,
                )
        mirrors = _mapping(parity.get("mirror_inventory"))
        mirror_rows = _rows(mirrors.get("rows"))
        mirror_summary = _mapping(mirrors.get("summary"))
        if _mapping(mirrors.get("source")) != source or mirror_summary.get("total") != len(
            mirror_rows
        ):
            self.error(
                "current-mirror-source",
                "AMD mirror inventory must use the same current main pin and exact physical row count",
                relpath,
            )
        for key in ("required", "optional", "soft_fail"):
            if mirror_summary.get(key) != sum(bool(_mapping(row).get(key)) for row in mirror_rows):
                self.error(
                    "current-mirror-counts",
                    f"AMD mirror {key} count disagrees with current source flags",
                    relpath,
                )
        by_kind = mirror_summary.get("by_kind")
        if by_kind is not None:
            kinds = Counter(_mapping(row).get("kind") for row in mirror_rows)
            if (
                not isinstance(by_kind, dict)
                or set(by_kind) != {"gpu_mirror", "cpu_mirror", "native"}
                or any(by_kind.get(kind) != kinds[kind] for kind in by_kind)
                or sum(kinds.values()) != len(mirror_rows)
                or set(kinds) - set(by_kind)
            ):
                self.error(
                    "current-mirror-kinds",
                    "AMD test-group kind breakdown must reconcile with the published rows",
                    relpath,
                )
        for raw_row in mirror_rows:
            row = _mapping(raw_row)
            required_flag = not bool(row.get("optional") or row.get("soft_fail"))
            expected_url = (
                f"https://github.com/vllm-project/vllm/blob/{commit}/{row.get('source_file')}"
            )
            if row.get("required") is not required_flag or row.get("source_url") != expected_url:
                self.error("current-mirror-provenance", "AMD mirrors require exact pinned source links and independent optional/soft-fail flags", relpath)

    def audit_agent_health_started_coverage(self, agent_health: dict, relpath: str) -> None:
        """Validate fresh source-cohort authority separately from observed history."""
        retention = _mapping(agent_health.get("retention"))
        raw_scope = retention.get("pipeline_scope")
        if raw_scope is None:
            return
        proof_fields = {
            "version", "basis", "collected_to", "requested_days", "exhaustive",
            "discovery_legs", "active_build_states", "attempt_policy", "terminal_time_policy",
            "eligible_completion", "finished_job_source", "day_basis",
            "branch",
        }
        if isinstance(raw_scope, dict) and not proof_fields.intersection(raw_scope):
            # Historical CI-only ledgers remain observations. Their old
            # created-build coverage metadata cannot authorize exact rates.
            return
        scope = _mapping(raw_scope)
        invalid = []
        version = scope.get("version")
        if type(version) is not int or version not in (1, 2, 3):
            invalid.append("version")
        expected_basis = (
            "terminal_jobs_by_build_created_at" if type(version) is int and version in (2, 3)
            else "terminal_jobs_by_started_at"
        )
        if scope.get("basis") != expected_basis:
            invalid.append("basis")
        if scope.get("attempt_policy") != "every_executed_attempt":
            invalid.append("attempt_policy")
        if scope.get("terminal_time_policy") != "finished_at_or_terminal_build_bound_for_canceled":
            invalid.append("terminal_time_policy")
        if scope.get("exhaustive") is not True:
            invalid.append("exhaustive")
        legs = scope.get("discovery_legs")
        expected_legs = {"created"} if type(version) is int and version in (2, 3) else {"created", "older_finished", "older_active"}
        if not isinstance(legs, dict) or set(legs) != expected_legs or any(value is not True for value in legs.values()):
            invalid.append("discovery_legs")
        if type(version) is int and version in (2, 3):
            if agent_health.get("pipelines") != ["ci"]:
                invalid.append("pipelines")
            if scope.get("eligible_completion") != "current_ci_build_creation_cohort_with_provable_completion":
                invalid.append("eligible_completion")
            if scope.get("day_basis") != "build_created_at_utc":
                invalid.append("day_basis")
            if "finished_job_source" in scope:
                invalid.append("finished_job_source")
            if "active_build_states" in scope:
                invalid.append("active_build_states")
        else:
            states = scope.get("active_build_states")
            expected_states = {"creating", "scheduled", "running", "failing", "blocked", "canceling"}
            if not isinstance(states, list) or not all(isinstance(state, str) for state in states) or len(states) != len(expected_states) or set(states) != expected_states:
                invalid.append("active_build_states")
            if "eligible_completion" in scope or "finished_job_source" in scope or "day_basis" in scope:
                invalid.append("proof_version_fields")
        if type(version) is int and version == 3:
            if scope.get("branch") != "main" or agent_health.get("branches") != ["main"]:
                invalid.append("branch_scope")
            if agent_health.get("job_scope") != "amd_gpu" or agent_health.get("hardware_scope") != "amd_mi_gpu":
                invalid.append("hardware_scope")
        elif "branch" in scope or "branches" in agent_health:
            invalid.append("proof_version_branch")

        def utc_second(value: Any) -> datetime | None:
            if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|\+00:00)", value):
                return None
            return _parse_timestamp(value)

        start = utc_second(scope.get("collected_from"))
        end = utc_second(scope.get("collected_to"))
        generated = utc_second(agent_health.get("generated_at"))
        requested = scope.get("requested_days")
        requested_valid = type(requested) is int and 1 <= requested <= 60
        if not requested_valid:
            invalid.append("requested_days")
        if start is None or end is None or generated is None or start >= end or end != generated:
            invalid.append("collection_interval")
        elif requested_valid and start != (end - timedelta(days=requested)).replace(hour=0, minute=0, second=0, microsecond=0):
            invalid.append("requested_interval_alignment")
        if type(retention.get("configured_days")) is not int or retention["configured_days"] != 60 or type(agent_health.get("max_window_days")) is not int or agent_health["max_window_days"] != 60:
            invalid.append("configured_window")
        if not isinstance(retention.get("byte_limited"), bool):
            invalid.append("byte_limited")
        dropped = retention.get("dropped_oldest_day_count")
        if not _is_nonnegative_int(dropped):
            invalid.append("dropped_oldest_day_count")
        original_days = retention.get("original_day_count")
        retained_days = retention.get("retained_day_count")
        if not _is_nonnegative_int(original_days) or not _is_nonnegative_int(retained_days) or not _is_nonnegative_int(dropped) or _safe_int(original_days) != _safe_int(retained_days) + _safe_int(dropped):
            invalid.append("retained_day_accounting")
        complete = scope.get("complete_window")
        if not isinstance(complete, bool):
            invalid.append("complete_window")
        elif start is not None and end is not None and _is_nonnegative_int(dropped):
            expected_complete = start <= end - timedelta(days=60) and dropped == 0
            if complete is not expected_complete:
                invalid.append("complete_window")
        if invalid:
            self.error(
                "operations-agent-health-started-coverage",
                f"Agent-health source coverage proof is invalid: {', '.join(invalid)}",
                relpath,
            )

    def audit_agent_health(self, payload: dict, relpath: str) -> None:
        """Cross-check the pre-aggregated AMD CI agent-health block.

        collect_agent_health.py discovers terminal AMD MI runs from ci/main builds
        and ships compact per-node/day reliability rollups plus bounded exact
        failing-run evidence. Version 3 identifies main builds created within
        the UTC cohort, with a recorded finish or valid final-parent completion
        bound; earlier proof versions retain their explicit manual scope.
        Compact accounting keeps table counts exact
        when link evidence is shortened; the frontend clusters only retained
        evidence client-side. This audits the block's meta, accounting, rollup
        shape, and the AMD scoping of the shipped failing runs.
        """
        agent_health = _mapping(payload.get("amd_agent_health"))
        if not agent_health:
            self.error(
                "operations-agent-health-missing",
                "Operations snapshot omits the amd_agent_health block",
                relpath,
            )
            return
        for key in ("window_options", "cofailure_window_options"):
            if not _rows(agent_health.get(key)):
                self.error(
                    "operations-agent-health-options",
                    f"amd_agent_health must publish {key} for the control presets",
                    relpath,
                )
        if _safe_int(agent_health.get("default_cofailure_window_mins")) <= 0:
            self.error(
                "operations-agent-health-cofail-default",
                "amd_agent_health must publish a positive default_cofailure_window_mins",
                relpath,
            )

        def _is_amd_gpu_queue(queue: str) -> bool:
            # GPU-only scope (amd_mi<model>), excluding the retired amd_mi355b family.
            q = str(queue or "").casefold()
            return q.startswith("amd_mi") and not q.startswith("amd_mi355b")

        # Per-node/day rollup shape: [runs, soft, hard, canceled], soft+hard+canceled
        # never exceed runs, and every row carries an identifiable day + node.
        node_days = _rows(agent_health.get("node_days"))
        bad_rollups = 0
        for raw_row in node_days:
            row = _mapping(raw_row)
            if not row.get("d") or not row.get("nd"):
                bad_rollups += 1
                continue
            for bucket_key in ("a", "n"):
                bucket = _rows(row.get(bucket_key))
                if len(bucket) != 4:
                    bad_rollups += 1
                    break
                runs, soft, hard, canceled = (_safe_int(v) for v in bucket)
                if soft + hard + canceled > runs or min(runs, soft, hard, canceled) < 0:
                    bad_rollups += 1
                    break
        if bad_rollups:
            self.error(
                "operations-agent-health-rollup-shape",
                f"{bad_rollups} node_days rollup rows are malformed (bad bucket / day / node)",
                relpath,
            )

        # Every shipped exact failure-evidence row must remain AMD-GPU scoped.
        failing = _rows(agent_health.get("failing_runs"))
        non_amd = [
            _mapping(run).get("q")
            for run in failing
            if not _is_amd_gpu_queue(_mapping(run).get("q"))
        ]
        if non_amd:
            self.error(
                "operations-agent-health-queue-scope",
                f"{len(non_amd)} agent-health failing runs are on non-AMD-GPU queues, e.g. {non_amd[:3]}",
                relpath,
            )
        bad_state = [
            _mapping(run).get("s")
            for run in failing
            if _mapping(run).get("s") not in ("hard", "soft")
        ]
        if bad_state:
            self.error(
                "operations-agent-health-failing-state",
                f"{len(bad_state)} failing runs have a non-failure state, e.g. {bad_state[:3]}",
                relpath,
            )
        # Every failing run carries an attribution; the node-suspect flag (i)
        # is exactly "attributed to the node or unexplained".
        bad_flag = [
            {key: _mapping(run).get(key) for key in ("i", "a")}
            for run in failing
            if _mapping(run).get("a") not in AGENT_HEALTH_ATTRIBUTIONS
            or _mapping(run).get("i") != int(_mapping(run).get("a") in AGENT_HEALTH_NODE_SUSPECT)
        ]
        if bad_flag:
            self.error(
                "operations-agent-health-infra-flag",
                f"{len(bad_flag)} failing runs have a bad attribution or node-suspect flag, e.g. {bad_flag[:3]}",
                relpath,
            )

        accounting = _rows(agent_health.get("failure_accounting"))
        if accounting:
            malformed_accounting = []
            accounted = 0
            for raw_row in accounting:
                row = _mapping(raw_row)
                count = row.get("c")
                if (
                    not row.get("d")
                    or not row.get("nd")
                    or row.get("s") not in ("hard", "soft")
                    or row.get("a") not in AGENT_HEALTH_ATTRIBUTIONS
                    or row.get("i") != int(row.get("a") in AGENT_HEALTH_NODE_SUSPECT)
                    or row.get("ng") not in (0, 1)
                    or row.get("bc") not in (0, 1)
                    or not _is_nonnegative_int(count)
                    or count <= 0
                ):
                    malformed_accounting.append(row)
                    continue
                accounted += count
            source_count = _safe_int(agent_health.get("infra_failure_count"))
            published_count = _safe_int(
                agent_health.get("published_failure_evidence_count")
            )
            retention = _mapping(agent_health.get("retention"))
            evidence_retention = _mapping(retention.get("failure_evidence"))
            accounting_retention = _mapping(retention.get("failure_accounting"))
            if malformed_accounting or (
                accounted != source_count
                or published_count != len(failing)
                or _safe_int(evidence_retention.get("source")) != source_count
                or _safe_int(evidence_retention.get("published")) != len(failing)
                or _safe_int(evidence_retention.get("omitted"))
                != source_count - len(failing)
                or bool(evidence_retention.get("complete_relative_to_source"))
                != (source_count == len(failing))
                or _safe_int(accounting_retention.get("accounted")) != source_count
                or accounting_retention.get("complete_relative_to_source") is not True
            ):
                self.error(
                    "operations-agent-health-accounting",
                    "agent-health compact failure accounting does not reconcile "
                    "with source and published evidence counts",
                    relpath,
                )

    def audit_operations_bundle(self) -> None:
        # Keep optional full-audit dependencies out of the DNS-only entrypoint.
        # The isolated DNS publisher deliberately validates under ``python -S``
        # so unrelated dashboard dependencies cannot stop its durable updates.
        from vllm.build_operations_snapshot import (
            ORG_SUMMARY_MAX_BYTES,
            ORG_SUMMARY_SCHEMA_VERSION,
            QUEUE_LIFECYCLE_NAME,
            build_org_summary,
        )
        from vllm.operations_bundle_contract import (
            OPERATIONS_CANARY_SECTION_MAX_BYTES,
            OPERATIONS_CANARY_SECTIONS,
            OPERATIONS_MANIFEST_MAX_BYTES,
            OPERATIONS_PRODUCER_BUNDLE_VERSION,
            OperationsBundleContractError,
            validate_operations_canary_budget,
        )

        relpath = "data/vllm/ci/operations_v2_manifest.json"
        manifest_path = self.root / relpath
        manifest = self.load_json(relpath, {})
        if not isinstance(manifest, dict):
            return
        if (
            manifest.get("schema_version") != 2
            or manifest.get("bundle_version") != OPERATIONS_PRODUCER_BUNDLE_VERSION
        ):
            self.error(
                "operations-bundle-schema",
                "operations manifest must use schema_version=2 and "
                f"bundle_version={OPERATIONS_PRODUCER_BUNDLE_VERSION}",
                relpath,
            )
        shell = _mapping(manifest.get("shell"))
        monolith = self.load_json("data/vllm/ci/operations_v2.json", {})
        if (
            shell.get("hardware_scope") != "amd_mi_gpu"
            or shell.get("hardware_scope") != _mapping(monolith).get("hardware_scope")
        ):
            self.error(
                "current-runtime-hardware-scope",
                "Operations shell must preserve the AMD MI GPU runtime authority of its snapshot",
                relpath,
            )
        if shell.get("generated_at") != _mapping(monolith).get("generated_at"):
            self.error(
                "operations-bundle-freshness",
                "operations shell and compatibility snapshot have different generation timestamps",
                relpath,
            )

        summary_descriptor = _mapping(manifest.get("organization_summary"))
        summary_relative = str(summary_descriptor.get("path") or "")
        summary_path = manifest_path.parent / summary_relative
        if summary_relative != "org_summary.json":
            self.error(
                "operations-bundle-org-summary-descriptor",
                "operations manifest must point to org_summary.json",
                relpath,
            )
        elif not summary_path.exists():
            self.error(
                "operations-bundle-org-summary-missing",
                "organization summary is missing",
                relpath,
            )
        else:
            summary = self.load_json(self.rel(summary_path), {})
            lifecycle = self.load_json(
                "data/vllm/ci/queue_lifecycle.json",
                {},
            )
            expected_summary = build_org_summary(
                _mapping(monolith),
                _mapping(lifecycle),
            )
            if summary != expected_summary:
                self.error(
                    "operations-bundle-org-summary-projection",
                    (
                        "org_summary.json does not match the authoritative "
                        "Operations and queue-lifecycle inputs"
                    ),
                    relpath,
                )
            summary_mapping = _mapping(summary)
            daily_waits = _mapping(
                _mapping(summary_mapping.get("queues")).get(
                    "daily_served_job_waits"
                )
            )
            wait_source = _mapping(daily_waits.get("source"))
            if daily_waits.get("reason") == "queue_scope_mismatch":
                # The lifecycle can only converge by resolving the registry again.
                lifecycle_scope = _mapping(_mapping(lifecycle).get("scope"))
                resolved_at = _parse_timestamp(
                    _mapping(lifecycle_scope.get("registry")).get("fetched_at")
                    or _mapping(lifecycle).get("generated_at")
                )
                summary_at = _parse_timestamp(summary_mapping.get("generated_at"))
                if summary_at and (
                    not resolved_at
                    or summary_at - resolved_at
                    > timedelta(hours=QUEUE_LIFECYCLE_SCOPE_MISMATCH_MAX_HOURS)
                ):
                    self.degradation(
                        "queue-lifecycle-scope-mismatch",
                        (
                            "queue lifecycle scope was last resolved at "
                            f"{resolved_at.isoformat() if resolved_at else 'an unknown time'}, "
                            f"over {QUEUE_LIFECYCLE_SCOPE_MISMATCH_MAX_HOURS}h before "
                            "the organization summary, and still differs from the "
                            "queue scope; daily waits stay withheld"
                        ),
                        "data/vllm/ci/queue_lifecycle.json",
                    )
            lifecycle_days = _rows(
                _mapping(_mapping(lifecycle).get("daily_wait_times")).get("days")
            )
            indexed_days = _rows(daily_waits.get("days"))
            if daily_waits.get("available") is True:
                expected_index = [
                    {
                        key: day.get(key)
                        for key in (
                            "date",
                            "start",
                            "end_exclusive",
                            "partial",
                            "sample_count",
                        )
                    }
                    for day in lifecycle_days
                    if isinstance(day, dict)
                ]
                lifecycle_sample_count = sum(
                    _safe_int(_mapping(day).get("sample_count"))
                    for day in lifecycle_days
                )
                if (
                    summary_mapping.get("schema_version")
                    != ORG_SUMMARY_SCHEMA_VERSION
                    or wait_source.get("path") != QUEUE_LIFECYCLE_NAME
                    or wait_source.get("schema_version")
                    != _mapping(lifecycle).get("schema_version")
                    or wait_source.get("key") != "daily_wait_times.days"
                    or wait_source.get("vector_key")
                    != "served_job_wait_seconds"
                    or daily_waits.get("source_generated_at")
                    != _mapping(lifecycle).get("generated_at")
                    or _safe_int(daily_waits.get("sample_count"))
                    != lifecycle_sample_count
                    or indexed_days != expected_index
                ):
                    self.error(
                        "operations-bundle-org-summary-source",
                        (
                            "organization summary daily waits must reference the "
                            "exact lifecycle vectors with matching schema, generation, "
                            "sample count, and UTC day bounds"
                        ),
                        relpath,
                    )
            summary_size = summary_path.stat().st_size
            if _safe_int(summary_descriptor.get("bytes")) != summary_size:
                self.error(
                    "operations-bundle-org-summary-size",
                    (
                        "organization summary reports "
                        f"{summary_descriptor.get('bytes')} bytes but file size is "
                        f"{summary_size}"
                    ),
                    relpath,
                )
            if summary_size > ORG_SUMMARY_MAX_BYTES:
                self.error(
                    "operations-bundle-org-summary-budget",
                    (
                        f"organization summary is {summary_size} bytes; "
                        f"budget is {ORG_SUMMARY_MAX_BYTES} bytes"
                    ),
                    relpath,
                )

        expected = {
            "nightly", "amd_test_health", "amd_agent_health", "comparison",
            "reliability", "definition_parity", "test_group_parity",
            "queue", "omni", "diagnostics",
        }
        sections = _mapping(manifest.get("sections"))
        retired_sections = {"gating", "trajectory", "comparison_retry_evidence", "ownership"} & set(sections)
        if retired_sections:
            self.error("operations-bundle-retired-sections", f"Operations manifest publishes retired sections: {sorted(retired_sections)}", relpath)
        missing = expected - set(sections)
        if missing:
            self.error(
                "operations-bundle-sections",
                f"operations manifest is missing lazy sections: {sorted(missing)}",
                relpath,
            )

        section_sizes: dict[str, int] = {}
        root = manifest_path.parent.resolve()
        for name, raw_descriptor in sections.items():
            descriptor = _mapping(raw_descriptor)
            relative = str(descriptor.get("path") or "")
            path = (manifest_path.parent / relative).resolve()
            if not relative or not path.is_relative_to(root):
                self.error(
                    "operations-bundle-path",
                    f"section {name} has an unsafe path: {relative!r}",
                    relpath,
                )
                continue
            if not path.exists():
                declared_size = _safe_int(descriptor.get("bytes"))
                section_sizes[name] = declared_size
                continue
            size = path.stat().st_size
            section_sizes[name] = size
            if _safe_int(descriptor.get("bytes")) != size:
                self.error(
                    "operations-bundle-size",
                    f"section {name} reports {descriptor.get('bytes')} bytes but file size is {size}",
                    relpath,
                )
            try:
                section = json.loads(
                    path.read_text(),
                    parse_constant=_reject_nonfinite_json_constant,
                )
            except (OSError, UnicodeError, ValueError) as exc:
                self.error(
                    "operations-bundle-json",
                    f"section {name} is not valid JSON: {exc}",
                    self.rel(path),
                )
                continue
            if not isinstance(section, dict):
                self.error(
                    "operations-bundle-shape",
                    f"section {name} must contain a JSON object",
                    self.rel(path),
                )

        manifest_size = manifest_path.stat().st_size if manifest_path.exists() else 0
        health_overview_bytes = (
            manifest_size
            + section_sizes.get("nightly", 0)
            + section_sizes.get("amd_test_health", 0)
        )
        canary_bundle_bytes = manifest_size + sum(
            section_sizes.get(name, 0) for name in OPERATIONS_CANARY_SECTIONS
        )
        queue_budget = OPERATIONS_CANARY_SECTION_MAX_BYTES["queue"]
        comparison_budget = OPERATIONS_CANARY_SECTION_MAX_BYTES["comparison"]
        if manifest_size > OPERATIONS_MANIFEST_MAX_BYTES:
            self.error(
                "operations-home-payload-budget",
                (
                    f"first-render shell is {manifest_size} bytes; budget is "
                    f"{OPERATIONS_MANIFEST_MAX_BYTES}"
                ),
                relpath,
            )
        try:
            validate_operations_canary_budget(
                manifest_bytes=manifest_size,
                section_bytes=section_sizes,
            )
        except OperationsBundleContractError as exc:
            self.error(
                "operations-health-payload-budget",
                str(exc),
                relpath,
            )
        if section_sizes.get("queue", 0) > queue_budget:
            self.error(
                "operations-queue-payload-budget",
                f"queue section is {section_sizes['queue']} bytes; budget is {queue_budget}",
                relpath,
            )
        if section_sizes.get("comparison", 0) > comparison_budget:
            self.error(
                "operations-comparison-payload-budget",
                (
                    "current five-nightly latency comparison section is "
                    f"{section_sizes['comparison']} bytes; budget is "
                    f"{comparison_budget}"
                ),
                relpath,
            )
        self.report.metrics["operations_bundle"] = {
            "manifest_bytes": manifest_size,
            "health_overview_bytes": health_overview_bytes,
            "canary_bundle_bytes": canary_bundle_bytes,
            "section_bytes": section_sizes,
        }

    def audit_home_pr_issue_data(self) -> None:
        prs_payload = self.load_json("data/vllm/prs.json", {})
        issues_payload = self.load_json("data/vllm/issues.json", {})
        prs = prs_payload.get("prs") if isinstance(prs_payload, dict) else []
        issues = issues_payload.get("issues") if isinstance(issues_payload, dict) else []
        if not isinstance(prs, list) or not isinstance(issues, list):
            self.error("home-shape", "prs.json/issues.json must contain list payloads")
            return

        def retention_block(payload: object) -> dict[str, Any]:
            if not isinstance(payload, dict):
                return {}
            block = payload.get("publication_retention")
            return block if isinstance(block, dict) else {}

        prs_retention = retention_block(prs_payload)
        issues_retention = retention_block(issues_payload)
        for label, payload, retention in (
            ("prs", prs_payload, prs_retention),
            ("issues", issues_payload, issues_retention),
        ):
            rows_account = retention.get("rows") or {}
            source_aggregates = retention.get("source_aggregates") or {}
            if retention and (
                retention.get("aggregate_counts_complete") is not True
                or source_aggregates.get("total") != rows_account.get("source")
            ):
                self.error(
                    "home-retention-aggregates",
                    f"{label}.json source aggregates do not reconcile with retention",
                    f"data/vllm/{label}.json",
                )
            if (
                retention.get("complete_relative_to_source") is False
                and payload.get("count_semantics") != "lower_bound"
            ):
                self.error(
                    "home-retention-semantics",
                    f"{label}.json omits detail but is not marked lower_bound",
                    f"data/vllm/{label}.json",
                )

        repo = "vllm-project/vllm"
        pr_by_number = {p.get("number"): p for p in prs if isinstance(p, dict)}
        issue_by_number = {i.get("number"): i for i in issues if isinstance(i, dict)}
        linked_refs = 0

        for issue in issues:
            if (issue.get("state") or "").lower() != "open":
                self.error(
                    "project-issue-not-open",
                    f"Issue #{issue.get('number')} is in issues.json but is not open",
                    "data/vllm/issues.json",
                )
            if issue.get("repo") and issue.get("repo") != repo:
                self.error(
                    "project-issue-repo",
                    f"Issue #{issue.get('number')} belongs to {issue.get('repo')}, expected {repo}",
                    "data/vllm/issues.json",
                )
            if "projects/39" not in (issue.get("project_url") or ""):
                self.error(
                    "project-issue-source",
                    f"Issue #{issue.get('number')} is missing the project #39 source URL",
                    "data/vllm/issues.json",
                )
            for ref in issue.get("linked_prs") or []:
                if not same_repo(ref.get("repo"), repo):
                    continue
                number = ref.get("number")
                linked_refs += 1
                if number not in pr_by_number:
                    self.error(
                        "linked-ci-pr-missing",
                        f"Issue #{issue.get('number')} links PR #{number}, but prs.json does not include it",
                        "data/vllm/prs.json",
                    )
                    continue
                pr = pr_by_number[number]
                if not pr.get("is_ci_pr"):
                    self.error(
                        "linked-ci-pr-untagged",
                        f"PR #{number} is linked from issue #{issue.get('number')} but is_ci_pr is false",
                        "data/vllm/prs.json",
                    )
                if issue.get("number") not in (pr.get("ci_issue_numbers") or []):
                    self.error(
                        "ci-pr-issue-backlink",
                        f"PR #{number} lacks ci_issue_numbers backlink to issue #{issue.get('number')}",
                        "data/vllm/prs.json",
                    )

        for pr in prs:
            number = pr.get("number")
            labels = {str(label).lower() for label in pr.get("labels") or []}
            expected_rocm = "rocm" in labels
            if bool(pr.get("is_rocm_pr")) != expected_rocm:
                self.error(
                    "rocm-pr-tag",
                    f"PR #{number} has is_rocm_pr={pr.get('is_rocm_pr')} but labels={sorted(labels)}",
                    "data/vllm/prs.json",
                )
            ci_issue_numbers = pr.get("ci_issue_numbers") or []
            relationships_complete = (
                (prs_retention.get("relationship_refs") or {}).get(
                    "complete_relative_to_source"
                )
                is not False
            )
            if (
                bool(pr.get("is_ci_pr")) != bool(ci_issue_numbers)
                and not (pr.get("is_ci_pr") and not relationships_complete)
            ):
                self.error(
                    "ci-pr-tag",
                    f"PR #{number} has inconsistent is_ci_pr and ci_issue_numbers",
                    "data/vllm/prs.json",
                )
            for issue_number in ci_issue_numbers:
                if issue_number not in issue_by_number:
                    self.error(
                        "ci-pr-issue-missing",
                        f"PR #{number} points at issue #{issue_number}, but issues.json does not include it",
                        "data/vllm/issues.json",
                    )
            tags = pr.get("custom_tags") or []
            if pr.get("is_ci_pr") and "CI" not in tags:
                self.error("ci-custom-tag", f"PR #{number} is CI but missing custom CI tag")
            if pr.get("is_rocm_pr") and "ROCm" not in tags:
                self.error("rocm-custom-tag", f"PR #{number} is ROCm but missing custom ROCm tag")

        open_prs = [p for p in prs if (p.get("state") or "").lower() == "open"]
        prs_source = ((prs_retention.get("rows") or {}).get("source"))
        issues_source = ((issues_retention.get("rows") or {}).get("source"))
        self.report.metrics["home"] = {
            "prs": len(prs),
            "source_prs": prs_source if isinstance(prs_source, int) else len(prs),
            "open_prs": len(open_prs),
            "ci_prs": sum(1 for p in open_prs if p.get("is_ci_pr")),
            "rocm_prs": sum(1 for p in open_prs if p.get("is_rocm_pr")),
            "project_issues": len(issues),
            "source_project_issues": (
                issues_source if isinstance(issues_source, int) else len(issues)
            ),
            "linked_issue_pr_refs": linked_refs,
        }

    def _pass_rate_contract_enabled(
        self,
        version: Any,
        *,
        label: str,
        path: str,
        code_prefix: str,
    ) -> bool:
        if version is None:
            self.warning(
                f"{code_prefix}-legacy",
                (
                    f"{label} is an unversioned legacy payload; explicit pass-rate "
                    "fields will be required after its next producer collection"
                ),
                path,
            )
            return False
        if not _is_nonnegative_int(version) or version != 1:
            self.error(
                f"{code_prefix}-version",
                f"{label} pass_rate_contract_version={version!r}, expected 1",
                path,
            )
            return False
        return True

    def _audit_percentage_rate(
        self,
        record: dict,
        *,
        label: str,
        path: str,
        code_prefix: str,
        percentage_field: str,
        basis_field: str,
        expected_basis: str,
        expected_percentage: float | None,
        decimal_places: int,
        legacy_is_ratio: bool,
    ) -> None:
        basis = record.get(basis_field)
        if basis != expected_basis:
            self.error(
                f"{code_prefix}-basis",
                f"{label} {basis_field}={basis!r}, expected {expected_basis!r}",
                path,
            )

        percentage = record.get(percentage_field)
        percentage_valid = _is_finite_number(percentage) and 0 <= percentage <= 100
        if not percentage_valid:
            self.error(
                f"{code_prefix}-pct",
                f"{label} {percentage_field}={percentage!r}, expected a finite value from 0 to 100",
                path,
            )

        legacy = record.get("pass_rate")
        legacy_upper_bound = 1 if legacy_is_ratio else 100
        legacy_valid = (
            _is_finite_number(legacy)
            and 0 <= legacy <= legacy_upper_bound
        )
        if not legacy_valid:
            unit = "0 to 1 ratio" if legacy_is_ratio else "0 to 100 percentage"
            self.error(
                f"{code_prefix}-alias",
                f"{label} legacy pass_rate={legacy!r}, expected a finite {unit}",
                path,
            )

        tolerance = (10 ** -decimal_places) / 2 + 1e-12
        if (
            percentage_valid
            and expected_percentage is not None
            and not math.isclose(
                float(percentage),
                expected_percentage,
                rel_tol=0,
                abs_tol=tolerance,
            )
        ):
            self.error(
                f"{code_prefix}-math",
                f"{label} {percentage_field}={percentage!r}, expected {expected_percentage}",
                path,
            )

        if legacy_valid:
            normalized_legacy = float(legacy) * (100 if legacy_is_ratio else 1)
            disagrees_with_percentage = (
                percentage_valid
                and not math.isclose(
                    float(percentage),
                    normalized_legacy,
                    rel_tol=0,
                    abs_tol=tolerance,
                )
            )
            disagrees_with_math = (
                expected_percentage is not None
                and not math.isclose(
                    normalized_legacy,
                    expected_percentage,
                    rel_tol=0,
                    abs_tol=tolerance,
                )
            )
            if disagrees_with_percentage or disagrees_with_math:
                self.error(
                    f"{code_prefix}-alias",
                    (
                        f"{label} {percentage_field}={percentage!r} disagrees with "
                        f"legacy pass_rate={legacy!r}"
                    ),
                    path,
                )

    def _audit_ci_health_build_rate(self, build: dict, label: str) -> None:
        path = "data/vllm/ci/ci_health.json"
        passed = build.get("passed")
        failed = build.get("failed")
        expected_percentage = None
        if not _is_nonnegative_int(passed) or not _is_nonnegative_int(failed):
            self.error(
                "ci-health-test-pass-rate-counts",
                f"{label} passed/failed assertion counts must be non-negative integers",
                path,
            )
        else:
            ran = passed + failed
            expected_percentage = round(passed / ran * 100, 2) if ran else 0.0
        self._audit_percentage_rate(
            build,
            label=label,
            path=path,
            code_prefix="ci-health-test-pass-rate",
            percentage_field="test_pass_rate_pct",
            basis_field="test_pass_rate_basis",
            expected_basis="pytest_assertions_excluding_skipped",
            expected_percentage=expected_percentage,
            decimal_places=2,
            legacy_is_ratio=True,
        )

    def _audit_current_runtime_build(self, row: dict, side: str, relpath: str) -> None:
        number = row.get("build_number") or row.get("number")
        url = row.get("build_url") or row.get("web_url")
        if row.get("pipeline") not in {side, "ci"} or row.get("branch") != "main" or not _buildkite_url_matches(url, "ci", number):
            self.error("current-runtime-source", f"{side} runtime must identify exact upstream ci main build metadata", relpath)
        wrong_hardware = [hardware for hardware in _mapping(row.get("by_hardware")) if not is_mi_hardware(hardware)]
        if wrong_hardware:
            self.error("current-runtime-hardware-scope", f"{side} runtime includes hardware outside its GPU roster: {wrong_hardware}", relpath)

    def audit_ci_health(self) -> None:
        health = self.load_json("data/vllm/ci/ci_health.json", {})
        if not isinstance(health, dict):
            return
        if health.get("hardware_scope") != "amd_mi_gpu" or health.get("job_scope") != "amd_gpu" or "upstream" in health:
            self.error("current-runtime-hardware-scope", "Current CI health must contain only the explicitly recomputed AMD MI GPU runtime role", "data/vllm/ci/ci_health.json")

        rate_contract_enabled = self._pass_rate_contract_enabled(
            health.get("pass_rate_contract_version"),
            label="ci_health.json",
            path="data/vllm/ci/ci_health.json",
            code_prefix="ci-health-pass-rate-contract",
        )

        metrics: dict[str, Any] = {}
        for side, suffix in (("amd", "amd"),):
            latest = ((health.get(side) or {}).get("latest_build") or {})
            if not latest:
                self.error("ci-health-latest", f"ci_health.json lacks {side}.latest_build")
                continue
            for key in ("latest_build", "latest_test_signal_build", "latest_pipeline_build"):
                current = _mapping(_mapping(health.get(side)).get(key))
                if current:
                    self._audit_current_runtime_build(current, side, "data/vllm/ci/ci_health.json")
            path = self.latest_result_file(suffix)
            if path is not None:
                from vllm.pipelines import pipeline_job_matches_scope
                for result in self.load_jsonl(self.rel(path)):
                    if result.get("pipeline") != "ci" or not pipeline_job_matches_scope({"job_name": result.get("job_name")}, side):
                        self.error("current-runtime-result-scope", f"{side} latest result shard includes a job from another hardware scope or legacy pipeline", self.rel(path))
            result_numbers = self.build_numbers_in_jsonl(path)
            build_number = latest.get("build_number") or latest.get("number")
            if result_numbers and build_number not in result_numbers:
                self.error(
                    "ci-health-jsonl-build-mismatch",
                    f"{side} ci_health latest build #{build_number} does not match {path.name} build numbers {sorted(result_numbers)}",
                    "data/vllm/ci/ci_health.json",
                    context={"pipeline": side},
                )
            total = latest.get("total_tests", 0)
            counted = latest.get("passed", 0) + latest.get("failed", 0) + latest.get("skipped", 0)
            if total != counted:
                self.error(
                    "ci-health-total",
                    f"{side} total_tests={total} but passed+failed+skipped={counted}",
                    "data/vllm/ci/ci_health.json",
                )
            if rate_contract_enabled:
                seen_rows: set[int] = set()
                for key in (
                    "latest_build",
                    "latest_test_signal_build",
                    "latest_pipeline_build",
                ):
                    row = _mapping(_mapping(health.get(side)).get(key))
                    if row and id(row) not in seen_rows:
                        seen_rows.add(id(row))
                        self._audit_ci_health_build_rate(row, f"{side}.{key}")
                for index, raw_row in enumerate(
                    _rows(_mapping(health.get(side)).get("builds"))
                ):
                    row = _mapping(raw_row)
                    if row and id(row) not in seen_rows:
                        seen_rows.add(id(row))
                        self._audit_ci_health_build_rate(
                            row,
                            f"{side}.builds[{index}]",
                        )
            metrics[side] = {
                "build_number": build_number,
                "total_tests": total,
                "groups": latest.get("unique_test_groups"),
                "by_hardware": {
                    hw: row.get("groups")
                    for hw, row in (latest.get("by_hardware") or {}).items()
                    if str(hw).startswith("mi")
                },
            }
        unattested = _mapping(health.get("source_attestation")).get("unattested_job_count")
        if isinstance(unattested, int) and unattested > 0:
            self.degradation(
                "ci-health-unattested-sources",
                f"{unattested} AMD jobs lack a pinned source definition and are grouped by label",
                "data/vllm/ci/ci_health.json",
            )
        self.report.metrics["ci_health"] = metrics

    def audit_ci_core(self) -> None:
        """Validate fresh raw CI evidence before analytics or Operations exist."""
        paths = (
            "data/vllm/ci/ci_health.json",
            "data/vllm/ci/amd_test_matrix.json",
            "data/vllm/ci/test_group_parity.json",
        )
        payloads = {}
        for path in paths:
            payload = self.load_json(path)
            if not isinstance(payload, dict):
                self.error(
                    "ci-core-object",
                    "Current CI core evidence must be a JSON object",
                    path,
                )
            payloads[path] = payload
        if any(not isinstance(payload, dict) for payload in payloads.values()):
            return
        health = payloads[paths[0]]
        matrix = payloads[paths[1]]
        runtime_commit = str(_mapping(matrix.get("source")).get("runtime_source_commit_sha") or "").casefold()
        for suffix in ("amd",):
            latest = _mapping(_mapping(health.get(suffix)).get("latest_build"))
            health_commit = str(latest.get("commit") or "").casefold()
            if suffix == "amd" and FULL_COMMIT_SHA_RE.fullmatch(runtime_commit) and health_commit not in (runtime_commit, runtime_commit[:12]):
                self.error(
                    "ci-core-runtime-commit",
                    f"{suffix} latest health commit does not match the pinned matrix runtime commit",
                    paths[0],
                )
            result_path = self.latest_result_file(suffix)
            if result_path is None:
                self.error(
                    "ci-core-result-missing",
                    f"Current CI core lacks the {suffix} result shard",
                    "data/vllm/ci/test_results",
                )
                continue
            results = self.load_jsonl(self.rel(result_path))
            valid_statuses = {"passed", "failed", "skipped", "error", "xfailed", "xpassed", "canceled"}
            if not results or any(
                not all(isinstance(row.get(key), str) and row[key].strip() for key in ("test_id", "job_id", "job_name"))
                or not isinstance(row.get("status"), str)
                or row["status"] not in valid_statuses
                or type(row.get("build_number")) is not int
                or row["build_number"] <= 0
                for row in results
            ) or not any(row.get("build_number") == latest.get("build_number") for row in results):
                self.error(
                    "ci-core-result-evidence",
                    f"Current CI core requires nonempty valid {suffix} result evidence for its latest build",
                    self.rel(result_path),
                )
        self.audit_ci_health()
        self.audit_amd_matrix(validate_analytics=False)
        parity_path = paths[2]
        parity = payloads[parity_path]
        if isinstance(parity, dict):
            self.audit_current_source_parity(parity, parity_path)

    def audit_current_completed_ci_transaction(self) -> bool:
        """Prove an active retry's replacement completed CI transaction.

        The current pipeline head remains visible, but it cannot supply final
        test evidence. The AMD MI completed signal must agree with its
        exact terminal analytics roster, job identities and immutable commit.
        """
        from vllm.pipelines import UPSTREAM_NIGHTLY_NAME_PATTERN, pipeline_job_matches_scope

        initial_errors = len(self.report.errors)
        health_path = "data/vllm/ci/ci_health.json"
        analytics_path = "data/vllm/ci/analytics.json"
        health = _mapping(self.load_json(health_path, {}))
        analytics = _mapping(self.load_json(analytics_path, {}))
        builds = _rows(_mapping(analytics.get("ci")).get("builds"))
        clock = _parse_timestamp(health.get("generated_at"))
        source = _mapping(_mapping(self.load_json("data/vllm/ci/amd_test_matrix.json", {})).get("source"))
        terminal_states = {
            "passed", "failed", "soft_fail", "soft_failed", "timed_out", "broken",
            "canceled", "cancelled", "blocked", "waiting_failed", "expired", "not_run", "skipped",
        }
        for side in ("amd",):
            selected = _ci_analytics_test_signal_build(analytics, health, side)
            number = selected.get("number")
            commit = str(selected.get("commit") or "").casefold()
            created = _parse_timestamp(selected.get("created_at"))
            finished = _parse_timestamp(selected.get("finished_at"))
            amd_complete = (
                _mapping(_mapping(health.get(side)).get("latest_test_signal_build")).get("amd_complete") is True
                and finished is None
                and selected.get("source_state", selected.get("state")) in AMD_COMPLETE_RUNNING_BUILD_STATES
            )
            if (
                type(number) is not int or number <= 0
                or (selected.get("source_state", selected.get("state")) not in {"passed", "failed"} and not amd_complete)
                or selected.get("branch") != "main"
                or not re.search(UPSTREAM_NIGHTLY_NAME_PATTERN, str(selected.get("message") or ""), re.I)
                or not _buildkite_url_matches(selected.get("web_url"), "ci", number)
                or not FULL_COMMIT_SHA_RE.fullmatch(commit)
                or created is None or clock is None
                or (finished is None and not amd_complete)
                or not created <= (finished or created) <= clock
                or sum(_mapping(row).get("number") == number for row in builds) != 1
            ):
                self.error("analytics-completed-cohort", f"{side} current retry evidence requires its exact completed main-ci nightly analytics roster", analytics_path)
                continue
            if side == "amd" and (
                source.get("pipeline") != "ci"
                or source.get("latest_build_number") != number
                or source.get("commit_sha") != commit
                or source.get("runtime_source_commit_sha") != commit
            ):
                self.error("current-runtime-completed-commit", "Matrix runtime must identify the AMD completed CI nightly and full analytics commit", "data/vllm/ci/amd_test_matrix.json")
            jobs = [_mapping(row) for row in _rows(selected.get("jobs")) if not _mapping(row).get("retried_in_job_id")]
            section = _mapping(health.get(side))
            for key in ("latest_build", "latest_test_signal_build"):
                signal = _mapping(section.get(key))
                if (
                    (signal.get("build_number") or signal.get("number")) != number
                    or signal.get("state") not in {"passed", "failed"}
                    or signal.get("branch") != "main"
                    or signal.get("active_retry") is not False
                    or signal.get("has_test_results") is not True
                    or str(signal.get("commit") or "").casefold() not in {commit, commit[:12]}
                    or not _buildkite_url_matches(signal.get("build_url") or signal.get("web_url"), "ci", number)
                ):
                    self.error("current-runtime-completed-signal", f"{side}.{key} must identify the same completed CI test signal and runtime commit", health_path)
            scoped_jobs = [job for job in jobs if pipeline_job_matches_scope(job, side)]
            identities = [job.get("job_id") or job.get("id") for job in scoped_jobs]
            if (
                not scoped_jobs or any(job.get("state") not in terminal_states for job in scoped_jobs)
                or any(not isinstance(identity, str) or not identity for identity in identities)
                or len(set(identities)) != len(identities)
                or any(job.get("url") not in {
                    f"https://buildkite.com/vllm/ci/builds/{number}#{identity}",
                    f"https://buildkite.com/vllm/ci/builds/{number}/steps/canvas?jid={identity}&tab=output",
                } for job, identity in zip(scoped_jobs, identities))
            ):
                self.error("analytics-completed-job-roster", f"{side} completed CI analytics needs an exhaustive terminal GPU job roster with unique identities", analytics_path)
            result_path = self.latest_result_file(side)
            results = self.load_jsonl(self.rel(result_path)) if result_path is not None else []
            allowed_ids = {identity for identity in identities if isinstance(identity, str)}
            if not results or any(
                type(row.get("build_number")) is not int or row.get("build_number") != number or row.get("pipeline") != "ci"
                or not all(isinstance(row.get(key), str) and row[key].strip() for key in ("test_id", "job_id", "job_name"))
                or row.get("status") not in {"passed", "failed", "skipped", "error", "xfailed", "xpassed", "canceled"}
                or row.get("job_id") not in allowed_ids
                or not pipeline_job_matches_scope({"job_name": row.get("job_name")}, side)
                for row in results
            ):
                self.error("current-runtime-completed-results", f"{side} latest JSONL must contain exact job evidence from the completed CI analytics roster", self.rel(result_path) if result_path is not None else "data/vllm/ci/test_results")
        return len(self.report.errors) == initial_errors

    def audit_root_test_results(self) -> None:
        path = "data/vllm/test_results.json"
        payload = self.load_json(path, {})
        if not isinstance(payload, dict):
            return
        if payload.get("hardware_scope") != "amd_mi_gpu" or "cuda" in payload:
            self.error("current-runtime-hardware-scope", "Root test results must contain only recomputed ROCm MI GPU execution evidence", path)

        rate_contract_enabled = self._pass_rate_contract_enabled(
            payload.get("pass_rate_contract_version"),
            label="test_results.json",
            path=path,
            code_prefix="root-test-results-pass-rate-contract",
        )

        metrics: dict[str, Any] = {}
        for platform in ("rocm",):
            block = payload.get(platform)
            if block is None:
                continue
            if not isinstance(block, dict):
                self.error(
                    "root-test-results-platform",
                    f"test_results.json {platform} must be an object",
                    path,
                )
                continue
            summary = _mapping(block.get("summary"))
            run_url = block.get("run_url")
            if run_url and not re.fullmatch(r"https://buildkite\.com/vllm/ci/builds/[1-9]\d*/?", str(run_url)):
                self.error("root-test-results-current-source", f"{platform} root results link to a legacy or non-ci build", path)
            if not rate_contract_enabled:
                continue
            assertions = _mapping(summary.get("test_assertions"))
            required_counts = ("total", "passed", "failed", "skipped")
            counts_valid = all(
                _is_nonnegative_int(assertions.get(key)) for key in required_counts
            )
            expected_percentage = None
            if not counts_valid:
                self.error(
                    "root-test-results-test-pass-rate-counts",
                    (
                        f"{platform}.summary.test_assertions must contain non-negative "
                        "integer total/passed/failed/skipped counts"
                    ),
                    path,
                )
            else:
                counted = (
                    assertions["passed"]
                    + assertions["failed"]
                    + assertions["skipped"]
                )
                if assertions["total"] != counted:
                    self.error(
                        "root-test-results-test-pass-rate-counts",
                        (
                            f"{platform}.summary.test_assertions.total={assertions['total']} "
                            f"but passed+failed+skipped={counted}"
                        ),
                        path,
                    )
                ran = assertions["passed"] + assertions["failed"]
                expected_percentage = (
                    round(assertions["passed"] / ran * 100, 1) if ran else 0.0
                )
            self._audit_percentage_rate(
                summary,
                label=f"{platform}.summary",
                path=path,
                code_prefix="root-test-results-test-pass-rate",
                percentage_field="test_pass_rate_pct",
                basis_field="test_pass_rate_basis",
                expected_basis="pytest_assertions_excluding_skipped",
                expected_percentage=expected_percentage,
                decimal_places=1,
                legacy_is_ratio=False,
            )
            metrics[platform] = {
                "test_assertions": assertions,
                "test_pass_rate_pct": summary.get("test_pass_rate_pct"),
            }
        self.report.metrics["root_test_results"] = metrics

    def audit_test_result_retention(self) -> None:
        """Require the private byte-limited floor to attest its exact shards."""
        relative = "data/vllm/ci/test_results/retention.json"
        path = self.root / relative
        if not path.exists():
            return
        from vllm.ci.reporter import validate_result_retention

        try:
            marker = validate_result_retention(path.parent)
        except (OSError, RuntimeError, ValueError) as exc:
            self.error(
                "test-result-retention-invalid",
                f"test-result retention marker is not bound to its exact shards: {exc}",
                relative,
            )
            return
        if marker is None:
            self.error(
                "test-result-retention-invalid",
                "test-result retention marker disappeared during validation",
                relative,
            )
            return
        self.report.metrics["test_result_retention"] = {
            "byte_limited": marker["byte_limited"],
            "retained_start": marker["retained_start"],
            "retained_end": marker["retained_end"],
            "shard_count": marker["shard_count"],
            "shard_bytes": marker["shard_bytes"],
        }

    def _audit_analytics_build_rate(self, summary: dict, label: str) -> None:
        path = "data/vllm/ci/analytics.json"
        passed = summary.get("passed")
        failed = summary.get("failed")
        terminal_builds = summary.get("terminal_builds")
        expected_percentage = None
        if (
            not _is_nonnegative_int(passed)
            or not _is_nonnegative_int(failed)
            or not _is_nonnegative_int(terminal_builds)
            or terminal_builds != passed + failed
        ):
            self.error(
                "analytics-build-pass-rate-counts",
                (
                    f"{label} passed/failed/terminal_builds must be non-negative "
                    "integers with terminal_builds = passed + failed"
                ),
                path,
            )
        else:
            expected_percentage = (
                round(passed / terminal_builds * 100, 1)
                if terminal_builds
                else 0.0
            )
        self._audit_percentage_rate(
            summary,
            label=label,
            path=path,
            code_prefix="analytics-build-pass-rate",
            percentage_field="build_pass_rate_pct",
            basis_field="build_pass_rate_basis",
            expected_basis="terminal_mi_job_attempts_all_green",
            expected_percentage=expected_percentage,
            decimal_places=1,
            legacy_is_ratio=False,
        )

    def audit_analytics(self) -> None:
        # Imported only for the complete dashboard audit; DNS-only validation
        # must remain independent of analytics packages and their dependencies.
        from vllm.ci.reliability_history import (
            hydrate_reliability_observations,
            validate_all_main_reliability,
        )

        analytics = self.load_json("data/vllm/ci/analytics.json", {})
        if not isinstance(analytics, dict):
            return
        health_path = self.root / "data/vllm/ci/ci_health.json"
        if health_path.exists():
            health = _mapping(self.load_json(self.rel(health_path), {}))
            if any(_mapping(_mapping(health.get(side)).get("latest_pipeline_build")).get("active_retry") is True for side in ("amd",)):
                self.audit_current_completed_ci_transaction()
        metrics: dict[str, Any] = {}

        for slug in ("ci",):
            block = analytics.get(slug)
            if not isinstance(block, dict):
                self.error("analytics-pipeline-missing", f"analytics.json missing {slug}")
                continue
            builds = _rows(block.get("builds"))
            if block.get("job_scope") != "amd_gpu" or block.get("hardware_scope") != "amd_mi_gpu" or "amd-ci" in analytics or "upstream" in analytics:
                self.error("analytics-runtime-hardware-scope", "Analytics must contain only explicitly recomputed MI GPU runtime aggregates from current ci", "data/vllm/ci/analytics.json")
            from vllm.pipelines import is_amd_ci_job
            if any(not isinstance(job, dict) or not is_amd_ci_job(job) for build in builds for job in _rows(_mapping(build).get("jobs"))):
                self.error("analytics-runtime-hardware-scope", "Analytics CI source roster includes CPU, no_gpu, CUDA or unknown jobs", "data/vllm/ci/analytics.json")
            rate_contract_enabled = self._pass_rate_contract_enabled(
                block.get("pass_rate_contract_version"),
                label=f"analytics.json[{slug}]",
                path="data/vllm/ci/analytics.json",
                code_prefix="analytics-pass-rate-contract",
            )
            if not builds:
                self.error("analytics-empty-builds", f"{slug} analytics has no builds")
                continue

            if rate_contract_enabled:
                self._audit_analytics_build_rate(
                    _mapping(block.get("summary")),
                    f"{slug}.summary",
                )

            suffix = "amd"
            latest_results = self.latest_result_file(suffix)
            result_numbers = self.build_numbers_in_jsonl(latest_results)
            latest = _ci_analytics_test_signal_build(analytics, health if health_path.exists() else {}, "amd")
            if result_numbers and latest.get("number") not in result_numbers:
                self.report_cross_surface_build_mismatch(
                    "analytics-jsonl-build-mismatch",
                    f"{slug} latest completed analytics build #{latest.get('number')} does not match {latest_results.name} build numbers {sorted(result_numbers)}",
                    "data/vllm/ci/analytics.json",
                    left_surface="ci_analytics",
                    left_build=latest.get("number"),
                    right_surface="ci_core",
                    right_build=max(result_numbers),
                    context={
                        "pipeline": "amd"
                    },
                )
            if result_numbers and latest.get("source") != "test_results":
                self.warning(
                    "analytics-source",
                    f"{slug} latest build is not sourced from parsed test_results",
                    "data/vllm/ci/analytics.json",
                )

            windows = _mapping(block.get("windows"))
            default_window = block.get("default_window")
            if default_window not in windows:
                self.error(
                    "analytics-default-window",
                    f"{slug} default_window={default_window!r} is absent from windows",
                    "data/vllm/ci/analytics.json",
                )
            for key in ("1d", "3d", "7d", "14d", "30d"):
                if key not in windows:
                    self.error(
                        "analytics-window-missing",
                        f"{slug} missing precomputed {key} window",
                        "data/vllm/ci/analytics.json",
                    )
            if rate_contract_enabled:
                for window_name, raw_window in windows.items():
                    window = _mapping(raw_window)
                    if "summary" in window:
                        self._audit_analytics_build_rate(
                            _mapping(window.get("summary")),
                            f"{slug}.windows[{window_name!r}].summary",
                        )

            chartable_builds = [
                b
                for b in _rows(_mapping(windows.get(default_window)).get("builds")) or builds
                if isinstance(b, dict) and _safe_int(b.get("total_jobs")) > 10
            ]
            if len(chartable_builds) < 2:
                self.error(
                    "analytics-chart-empty",
                    f"{slug} default window has fewer than two chartable builds",
                    "data/vllm/ci/analytics.json",
                )

            for raw_build in builds[:20]:
                build = _mapping(raw_build)
                jobs = _rows(build.get("jobs"))
                if build.get("total_jobs") != len(jobs):
                    self.error(
                        "analytics-total-jobs",
                        f"{slug} build #{build.get('number')} total_jobs={build.get('total_jobs')} but has {len(jobs)} jobs",
                        "data/vllm/ci/analytics.json",
                    )
                state_counts = {
                    "passed": sum(
                        1 for j in jobs
                        if isinstance(j, dict) and j.get("state") == "passed"
                    ),
                    "failed": sum(
                        1
                        for j in jobs
                        if isinstance(j, dict)
                        and j.get("state") in {"failed", "timed_out", "broken"}
                    ),
                    "soft_failed": sum(
                        1 for j in jobs
                        if isinstance(j, dict) and j.get("state") == "soft_fail"
                    ),
                    "skipped": sum(
                        1 for j in jobs
                        if isinstance(j, dict) and j.get("state") == "skipped"
                    ),
                }
                for key, expected in state_counts.items():
                    if build.get(key, 0) != expected:
                        self.error(
                            "analytics-job-counts",
                            f"{slug} build #{build.get('number')} {key}={build.get(key)} but jobs imply {expected}",
                            "data/vllm/ci/analytics.json",
                        )

            rankings = _rows(block.get("duration_ranking"))
            too_long = [
                row
                for row in rankings
                if isinstance(row, dict)
                and isinstance(row.get("median_dur"), (int, float))
                and row["median_dur"] > 360
            ]
            if too_long:
                self.warning(
                    "analytics-duration-units",
                    f"{slug} has median job durations over 6h; check seconds/minutes conversion",
                    "data/vllm/ci/analytics.json",
                )
            all_main_metrics = None
            all_main = block.get("all_main_reliability") or {}
            if not all_main:
                if slug == "ci":
                    self.error(
                        "analytics-all-main-missing",
                        f"{slug} analytics must retain a separate all-main reliability cohort",
                        "data/vllm/ci/analytics.json",
                    )
            elif not isinstance(all_main, dict) or not isinstance(all_main.get("groups"), list):
                self.error(
                    "analytics-all-main-missing",
                    f"{slug} all-main reliability cohort is malformed",
                    "data/vllm/ci/analytics.json",
                )
            else:
                if not validate_all_main_reliability(all_main, slug):
                    self.error(
                        "analytics-all-main-schema",
                        f"{slug} all-main reliability cohort fails its versioned schema contract",
                        "data/vllm/ci/analytics.json",
                    )
                cohort = _mapping(all_main.get("cohort"))
                denominator = _mapping(all_main.get("denominator"))
                groups = _rows(all_main.get("groups"))
                provenance = _mapping(all_main.get("provenance"))
                collection = _mapping(provenance.get("collection"))
                cohort_builds_rows = _rows(all_main.get("builds"))
                build_states = cohort.get("build_states")
                expected_endpoint = f"/organizations/vllm/pipelines/{slug}/builds"
                if (
                    cohort.get("id") != f"{slug}-main-completed-pass-fail"
                    or cohort.get("branch") != "main"
                    or cohort.get("pipeline") != slug
                    or not isinstance(build_states, list)
                    or any(not isinstance(state, str) for state in build_states)
                    or set(build_states) != {"failed", "passed"}
                    or provenance.get("pipeline") != slug
                    or _mapping(provenance.get("query")).get("branch") != "main"
                    or not str(provenance.get("endpoint") or "").endswith(expected_endpoint)
                    or cohort.get("exhaustive") is not True
                    or collection.get("exhaustive") is not True
                ):
                    self.error(
                        "analytics-all-main-branch",
                        (
                            f"{slug} all-main cohort does not prove the strict completed branch=main "
                            "Buildkite query"
                        ),
                        "data/vllm/ci/analytics.json",
                    )
                malformed_builds = [
                    row
                    for row in cohort_builds_rows
                    if not isinstance(row, dict)
                    or row.get("branch") != "main"
                    or str(row.get("state") or "").lower() not in {"failed", "passed"}
                    or not row.get("finished_at")
                    or not _buildkite_url_matches(row.get("url"), slug, row.get("number"))
                ]
                if malformed_builds or len(cohort_builds_rows) != _safe_int(cohort.get("build_count")):
                    self.error(
                        "analytics-all-main-build-provenance",
                        (
                            f"{slug} strict cohort has {len(malformed_builds)} malformed builds and "
                            f"{len(cohort_builds_rows)} rows for declared count {cohort.get('build_count')}"
                        ),
                        "data/vllm/ci/analytics.json",
                    )
                cohort_builds = _safe_int(cohort.get("build_count"))
                cohort_nightlies = _safe_int(cohort.get("canonical_nightly_build_count"))
                cohort_other_main = _safe_int(cohort.get("non_nightly_main_build_count"))
                if cohort_builds != cohort_nightlies + cohort_other_main:
                    self.error(
                        "analytics-all-main-cohort-composition",
                        (
                            f"all-main builds={cohort_builds}, canonical nightlies={cohort_nightlies}, "
                            f"other main={cohort_other_main}"
                        ),
                        "data/vllm/ci/analytics.json",
                    )
                eligible = sum(
                    _safe_int(_mapping(group).get("denominator")) for group in groups
                )
                expected_eligible = _safe_int(denominator.get("eligible_observations"))
                if eligible != expected_eligible:
                    self.error(
                        "analytics-all-main-denominator",
                        f"group denominators sum to {eligible}, cohort reports {expected_eligible}",
                        "data/vllm/ci/analytics.json",
                    )
                raw_observations = [
                    observation
                    for group in groups
                    for observation in _rows(_mapping(group).get("observations"))
                    if isinstance(observation, dict)
                ]
                try:
                    all_observations = hydrate_reliability_observations(
                        all_main,
                        raw_observations,
                        pipeline_slug=slug,
                    )
                except (KeyError, TypeError, ValueError):
                    all_observations = []
                    self.error(
                        "analytics-all-main-hydration",
                        f"{slug} has observations that cannot be rehydrated",
                        "data/vllm/ci/analytics.json",
                    )
                retained = [
                    observation
                    for observation in all_observations
                    if observation.get("eligible_for_reliability")
                ]
                cohort_build_numbers = {
                    _safe_int(_mapping(row).get("number"), -1)
                    for row in cohort_builds_rows
                    if _safe_int(_mapping(row).get("number"), -1) > 0
                }
                missing_links = sum(not observation.get("job_url") for observation in all_observations)
                wrong_pipeline_links = sum(
                    _safe_int(observation.get("build_number"), -1) not in cohort_build_numbers
                    or not _buildkite_url_matches(
                        observation.get("build_url"), slug, observation.get("build_number")
                    )
                    or not _buildkite_url_matches(
                        observation.get("job_url"),
                        slug,
                        observation.get("build_number"),
                        require_job=True,
                    )
                    for observation in all_observations
                )
                if missing_links or wrong_pipeline_links:
                    self.error(
                        "analytics-all-main-links",
                        (
                            f"{missing_links} retained observations lack an exact job URL and "
                            f"{wrong_pipeline_links} link to a different pipeline"
                        ),
                        "data/vllm/ci/analytics.json",
                    )
                retry = _mapping(block.get("main_retry_analysis"))
                retry_provenance = _mapping(retry.get("provenance"))
                attempts = _rows(retry.get("retry_attempts"))
                recoveries = _rows(retry.get("failed_then_passed_recoveries"))
                if slug == "ci" and retry.get("available") is True:
                    retry_cohort = _strict_positive_int_set(
                        retry_provenance.get("cohort_build_numbers")
                    )
                    invalid_retry = (
                        retry_provenance.get("source_pipeline") != "ci"
                        or retry_provenance.get("complete") is not True
                        or retry_cohort != cohort_build_numbers
                        or any(
                            not isinstance(row, dict)
                            or _safe_int(row.get("build_number"), -1) not in cohort_build_numbers
                            or not _buildkite_url_matches(
                                row.get("job_url") or row.get("url"),
                                "ci",
                                row.get("build_number"),
                                require_job=True,
                            )
                            for row in attempts
                        )
                        or any(
                            not isinstance(row, dict)
                            or _safe_int(row.get("build_number"), -1) not in cohort_build_numbers
                            or not _buildkite_url_matches(
                                row.get("failed_url"),
                                "ci",
                                row.get("build_number"),
                                require_job=True,
                            )
                            or not _buildkite_url_matches(
                                row.get("passed_url"),
                                "ci",
                                row.get("build_number"),
                                require_job=True,
                            )
                            for row in recoveries
                        )
                    )
                    if invalid_retry:
                        self.error(
                            "analytics-main-retry-provenance",
                            "CI retry evidence is not transitively bound to the exhaustive upstream cohort",
                            "data/vllm/ci/analytics.json",
                        )
                elif slug == "ci" and (attempts or recoveries):
                    self.error(
                        "analytics-main-retry-unavailable-rows",
                        "Unavailable retry analysis must not publish partial attempt rows",
                        "data/vllm/ci/analytics.json",
                    )
                retired = [
                    _mapping(group).get("name")
                    for group in groups
                    if is_retired_queue(_mapping(group).get("queue"))
                ]
                if retired:
                    self.error(
                        "analytics-retired-queue",
                        f"all-main reliability contains {len(retired)} retired queue variants",
                        "data/vllm/ci/analytics.json",
                    )
                all_main_metrics = {
                    "builds": cohort.get("build_count"),
                    "nightlies": cohort.get("canonical_nightly_build_count"),
                    "non_nightly_main": cohort.get("non_nightly_main_build_count"),
                    "groups": len(groups),
                    "eligible_observations": eligible,
                    "retained_linked_observations": len(all_observations) - missing_links,
                }
            metrics[slug] = {
                "builds": len(builds),
                "latest_build": latest.get("number"),
                "latest_source": latest.get("source"),
                "default_window": default_window,
                "failure_rankings": len(_rows(block.get("failure_ranking"))),
                "duration_rankings": len(_rows(block.get("duration_ranking"))),
            }
            if all_main_metrics is not None:
                metrics[slug]["all_main"] = all_main_metrics
        current_latency = _mapping(_mapping(analytics.get("ci")).get("current_nightly_latency"))
        self.audit_current_nightly_latency(
            current_latency, "data/vllm/ci/analytics.json",
            source_builds=_rows(_mapping(analytics.get("ci")).get("builds")),
            require_source_families=True,
        )
        if current_latency.get("unavailable_reason") == "current_nightly_source_family_unverified":
            self.degradation(
                "analytics-latency-source-family-unverified",
                "Current nightly latency is unavailable because a nightly lacks verified AMD source families",
                "data/vllm/ci/analytics.json",
            )
        self.report.metrics["analytics"] = metrics

    def amd_matrix_audit_view(
        self,
        matrix: dict[str, Any],
        stats: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any], bool]:
        """Return a strict published-detail view for a valid partial matrix."""
        relpath = "data/vllm/ci/amd_test_matrix.json"
        summary = _mapping(matrix.get("summary"))
        retention = matrix.get("publication_retention")
        if retention is None:
            return matrix, summary, False
        if not isinstance(retention, dict):
            self.error("matrix-publication-retention", "retention must be an object", relpath)
            return matrix, summary, False
        complete = retention.get("complete_relative_to_source")
        policy = retention.get("policy")
        if policy != AMD_MATRIX_RETENTION_POLICY:
            if complete is False:
                self.error(
                    "matrix-publication-retention",
                    "incomplete matrix detail requires the current retention contract",
                    relpath,
                )
            return matrix, summary, False

        ledger_names = (
            "logical_cohorts",
            "matrix_rows",
            "health_groups",
            "duplicate_groups",
            "mi355_classifications",
        )
        expected_keys = {
            "policy", "detail_contract", "max_bytes",
            "complete_relative_to_source", "aggregate_source_counts_complete",
            *ledger_names,
        }
        valid = True

        def reject(message: str) -> None:
            nonlocal valid
            valid = False
            self.error("matrix-publication-retention", message, relpath)

        if set(retention) != expected_keys:
            reject("retention ledger has an unexpected shape")
        if retention.get("detail_contract") != AMD_MATRIX_DETAIL_CONTRACT:
            reject("retention detail contract is unsupported")
        max_bytes = retention.get("max_bytes")
        if type(max_bytes) is not int or not 0 < max_bytes <= AMD_MATRIX_MAX_BYTES:
            reject("retention byte bound is invalid")
        if retention.get("aggregate_source_counts_complete") is not True:
            reject("retention does not attest complete source aggregates")

        ledgers: dict[str, dict[str, Any]] = {}
        fields = {"source", "published", "omitted", "complete_relative_to_source"}
        for name in ledger_names:
            row = retention.get(name)
            if not isinstance(row, dict) or set(row) != fields:
                reject(f"retention {name} ledger has an unexpected shape")
                continue
            values = (row.get("source"), row.get("published"), row.get("omitted"))
            if (
                any(type(value) is not int or value < 0 for value in values)
                or values[0] != values[1] + values[2]
                or type(row.get("complete_relative_to_source")) is not bool
                or row["complete_relative_to_source"] is not (values[2] == 0)
            ):
                reject(f"retention {name} ledger does not reconcile")
            ledgers[name] = row
        if (
            type(complete) is not bool
            or complete is not all(
                row.get("complete_relative_to_source") is True
                for row in ledgers.values()
            )
        ):
            reject("top-level retention completeness does not reconcile")

        policy_block = _mapping(matrix.get("best_hardware_policy"))
        collections = {
            "matrix_rows": matrix.get("rows"),
            "health_groups": matrix.get("health_groups"),
            "duplicate_groups": matrix.get("duplicate_groups"),
            "mi355_classifications": policy_block.get("mi355_classification"),
        }
        if any(
            not isinstance(rows, list)
            or any(not isinstance(row, dict) for row in rows)
            for rows in collections.values()
        ):
            reject("published detail collections must contain only objects")
            return matrix, summary, False
        rows = collections["matrix_rows"]
        health_groups = collections["health_groups"]
        duplicate_groups = collections["duplicate_groups"]
        classifications = collections["mi355_classifications"]
        for name, published in collections.items():
            if _mapping(ledgers.get(name)).get("published") != len(published):
                reject(f"retention {name} published count is not exact")

        row_ids = [row.get("id") for row in rows]
        health_ids = [group.get("id") for group in health_groups]
        duplicate_ids = [group.get("id") for group in duplicate_groups]
        canonical = (
            all(isinstance(value, str) and value for value in row_ids + health_ids + duplicate_ids)
            and len(set(row_ids)) == len(row_ids)
            and len(set(health_ids)) == len(health_ids)
            and len(set(duplicate_ids)) == len(duplicate_ids)
            and rows == sorted(rows, key=lambda row: (_safe_int(row.get("yaml_order")), str(row.get("id") or "")))
            and health_groups == sorted(health_groups, key=lambda group: (str(group.get("status") or ""), str(group.get("id") or "")))
            and duplicate_groups == sorted(duplicate_groups, key=lambda group: str(group.get("id") or ""))
            and classifications == sorted(classifications, key=lambda row: (str(row.get("row_id") or ""), str(row.get("health_group_id") or "")))
        )
        if not canonical:
            reject("published detail is not in canonical unique-ID order")

        retained_ids = set(row_ids)
        parents = {row_id: row_id for row_id in row_ids}

        def find(row_id: str) -> str:
            while parents[row_id] != row_id:
                parents[row_id] = parents[parents[row_id]]
                row_id = parents[row_id]
            return row_id

        for group, member_key in (
            *((group, "member_row_ids") for group in health_groups),
            *((group, "member_ids") for group in duplicate_groups),
        ):
            members = group.get(member_key)
            if (
                not isinstance(members, list)
                or not members
                or any(not isinstance(member, str) or not member for member in members)
                or len(set(members)) != len(members)
                or not set(members) <= retained_ids
            ):
                reject(f"published group {group.get('id')} has invalid row references")
                continue
            root = find(members[0])
            for member in members[1:]:
                other = find(member)
                if other != root:
                    parents[other] = root
        cohort_count = len({find(row_id) for row_id in row_ids})
        if _mapping(ledgers.get("logical_cohorts")).get("published") != cohort_count:
            reject("published connected-cohort count is not exact")

        if not valid or complete is True:
            return matrix, summary, False

        source_rows = _mapping(ledgers.get("matrix_rows")).get("source")
        source_cohorts = _mapping(ledgers.get("logical_cohorts")).get("source")
        source_duplicates = _mapping(ledgers.get("duplicate_groups")).get("source")
        if type(source_rows) is not int or source_rows <= 0:
            reject("an incomplete matrix must attest a non-empty source")
        if (
            type(source_cohorts) is not int
            or type(source_rows) is not int
            or not 1 <= source_cohorts <= source_rows
        ):
            reject("source connected-cohort count is outside the source row population")
        for name in ("unique_groups", "definition_rows", "configured_definition_cases"):
            if summary.get(name) != source_rows:
                reject(f"summary.{name} does not match the source row ledger")

        lower_fields = (
            "hardware_cells", "latest_matched_cells", "passing_cells", "failing_cells",
            "waiting_cells", "unknown_cells", "fully_shared_groups",
            "single_arch_groups", "multi_variant_cells",
        )
        if any(
            type(summary.get(name)) is not int or summary[name] < stats[name]
            for name in lower_fields
        ) or sum(summary.get(name, -1) for name in (
            "passing_cells", "failing_cells", "waiting_cells", "unknown_cells"
        )) != summary.get("hardware_cells"):
            reject("source matrix cell aggregates are invalid or below retained detail")

        duplicate_rows = summary.get("duplicate_definition_rows")
        reduced = summary.get("reduced_unique_groups")
        deduplicated = summary.get("deduplicated_configured_cases")
        retained_duplicate_rows = sum(len(group.get("member_ids") or []) for group in duplicate_groups)
        retained_reduced = len({str(row.get("duplicate_group_id") or row.get("id")) for row in rows})
        if (
            any(type(value) is not int or value < 0 for value in (source_duplicates, duplicate_rows, reduced, deduplicated))
            or summary.get("duplicate_clusters") != source_duplicates
            or duplicate_rows < max(retained_duplicate_rows, source_duplicates * 2)
            or reduced != source_rows - (duplicate_rows - source_duplicates)
            or deduplicated != reduced
            or reduced < retained_reduced
        ):
            reject("source duplicate/reduced-row aggregates do not reconcile")

        raw_architectures = matrix.get("architectures")
        architectures = _rows(raw_architectures)
        architecture_ids = [record.get("id") for record in architectures]
        architecture_ids_valid = all(
            isinstance(arch, str) and bool(arch) for arch in architecture_ids
        )
        if (
            not isinstance(raw_architectures, list)
            or len(architectures) != len(raw_architectures)
            or not architecture_ids_valid
            or (
                architecture_ids_valid
                and len(set(architecture_ids)) != len(architecture_ids)
            )
        ):
            reject("source architectures must have unique non-empty string ids")
        architecture_id_set = {
            arch for arch in architecture_ids if isinstance(arch, str) and arch
        }
        for row in rows:
            cells = row.get("cells")
            if (
                not isinstance(cells, dict)
                or set(cells) != architecture_id_set
                or any(not isinstance(cell, dict) for cell in cells.values())
            ):
                reject(f"published row {row.get('id')} has invalid architecture cells")
        if summary.get("architecture_count") != len(architectures):
            reject("source architecture count does not reconcile")
        arch_cells = arch_matched = 0
        for record in architectures:
            arch = str(record.get("id") or "")
            total = record.get("group_count")
            matched = record.get("nightly_match_count")
            published = _mapping(stats["by_arch"].get(arch))
            if (
                not arch or type(total) is not int or type(matched) is not int
                or total < int(published.get("total") or 0)
                or matched < int(published.get("matched") or 0) or matched > total
            ):
                reject(f"source architecture {arch or '<missing>'} aggregates are invalid")
                continue
            arch_cells += total
            arch_matched += matched
        if arch_cells != summary.get("hardware_cells") or arch_matched != summary.get("latest_matched_cells"):
            reject("source architecture aggregates do not match the summary")

        health_policies = _mapping(summary.get("health_policies"))
        best = _mapping(health_policies.get("best_hardware"))
        source_health = _mapping(ledgers.get("health_groups")).get("source")
        if (
            summary.get("source_health_group_count") != source_health
            or summary.get("health_group_count") != len(health_groups)
            or best.get("health_group_count") != source_health
            or best.get("included_groups") != source_health
            or best.get("published_health_group_count") != len(health_groups)
            or best.get("health_group_details_complete") is not False
            or best.get("group_ids") != health_ids
        ):
            reject("source/published health-group counts do not reconcile")
        mi355_total = next((row.get("group_count") for row in architectures if row.get("id") == "mi355"), 0)
        if _mapping(ledgers.get("mi355_classifications")).get("source") != mi355_total:
            reject("source MI355 classification count does not reconcile")

        policy_specs = {
            "reduced_ignore_mi355": (True, True),
            "reduced_include_mi355": (True, False),
            "definitions_ignore_mi355": (False, True),
            "definitions_include_mi355": (False, False),
        }
        published_policies = {
            name: self.matrix_health_policy_stats(
                rows, reduce_duplicates=flags[0], ignore_mi355_only=flags[1]
            )
            for name, flags in policy_specs.items()
        }

        def valid_source_counts(source: dict[str, Any], published: dict[str, Any], *, best_policy: bool = False) -> bool:
            names = (
                "passing_groups", "failed_only_groups", "mixed_groups", "waiting_groups",
                "unknown_groups", "failing_groups", "resolved_groups", "included_groups",
            ) + (() if best_policy else ("ignored_mi355_only_groups", "inherited_mi355_groups"))
            if any(type(source.get(name)) is not int or source[name] < int(published.get(name) or 0) for name in names):
                return False
            denominator = source["included_groups"] if best_policy else source["resolved_groups"]
            percentage = round(source["passing_groups"] / denominator * 100, 1) if denominator else None
            return (
                source["failing_groups"] == source["failed_only_groups"] + source["mixed_groups"]
                and source["resolved_groups"] == source["passing_groups"] + source["failing_groups"]
                and source["included_groups"] == source["resolved_groups"] + source["waiting_groups"] + source["unknown_groups"]
                and source.get("pass_percentage") == percentage
            )

        for name, published in published_policies.items():
            source = _mapping(health_policies.get(name))
            if not valid_source_counts(source, published) or (
                source.get("reduce_duplicates") is not policy_specs[name][0]
                or source.get("ignore_mi355_only") is not policy_specs[name][1]
            ):
                reject(f"source health policy {name} does not reconcile")
        observed_best = {
            "passing_groups": sum(group.get("status") == "passing" for group in health_groups),
            "failed_only_groups": sum(group.get("status") == "failed" for group in health_groups),
            "mixed_groups": 0,
            "waiting_groups": sum(group.get("status") == "waiting" for group in health_groups),
            "unknown_groups": sum(group.get("status") == "unknown" for group in health_groups),
        }
        observed_best["failing_groups"] = observed_best["failed_only_groups"]
        observed_best["resolved_groups"] = observed_best["passing_groups"] + observed_best["failing_groups"]
        observed_best["included_groups"] = len(health_groups)
        if not valid_source_counts(best, observed_best, best_policy=True):
            reject("source best-hardware aggregates do not reconcile")
        source_generic = best.get("generic_groups")
        source_sensitive = best.get("mi355_sensitive_groups")
        if (
            any(type(value) is not int for value in (source_generic, source_sensitive))
            or source_generic < sum(group.get("gate_kind") == "generic_best_hardware" for group in health_groups)
            or source_sensitive < sum(group.get("gate_kind") == "mi355_sensitive" for group in health_groups)
            or source_generic + source_sensitive != source_health
            or best.get("generic_group_count") != source_generic
            or best.get("mi355_sensitive_group_count") != source_sensitive
        ):
            reject("source best-hardware classification aggregates do not reconcile")
        for rule_name in ("mi355_sensitive_rules", "generic_alias_rules"):
            rules = policy_block.get(rule_name)
            rule_rows = _rows(rules)
            titles = [str(rule.get("title") or "") for rule in rule_rows]
            identities = (
                [str(rule.get("health_group_id") or "") for rule in rule_rows]
                if rule_name == "generic_alias_rules" and policy_block.get("generic_alias_match_policy")
                else titles
            )
            if (
                not isinstance(rules, list)
                or len(rule_rows) != len(rules)
                or any(not title or not str(rule.get("reason") or "") for title, rule in zip(titles, rule_rows))
                or any(not identity for identity in identities)
                or len(set(identities)) != len(identities)
            ):
                reject(f"source best-hardware {rule_name} are invalid")
        if not valid:
            return matrix, summary, False

        published_summary = dict(summary)
        published_summary.update({name: stats[name] for name in (
            "unique_groups", "architecture_count", *lower_fields,
        )})
        published_summary.update({
            "definition_rows": len(rows),
            "reduced_unique_groups": retained_reduced,
            "duplicate_clusters": len(duplicate_groups),
            "duplicate_definition_rows": retained_duplicate_rows,
            "health_group_count": len(health_groups),
        })
        published_best = dict(best)
        published_best.update(observed_best)
        published_best.update({
            "health_group_count": len(health_groups),
            "generic_groups": sum(group.get("gate_kind") == "generic_best_hardware" for group in health_groups),
            "generic_group_count": sum(group.get("gate_kind") == "generic_best_hardware" for group in health_groups),
            "mi355_sensitive_groups": sum(group.get("gate_kind") == "mi355_sensitive" for group in health_groups),
            "mi355_sensitive_group_count": sum(group.get("gate_kind") == "mi355_sensitive" for group in health_groups),
            "pass_percentage": round(observed_best["passing_groups"] / len(health_groups) * 100, 1) if health_groups else None,
        })
        published_summary["health_policies"] = {**health_policies, **published_policies, "best_hardware": published_best}

        rows_by_id = {str(row.get("id") or ""): row for row in rows}
        retained_sensitive_titles = {
            str(_mapping(rows_by_id.get(str(item.get("row_id") or ""))).get("canonical_title") or "")
            for item in classifications
            if item.get("classification") == "separate_gate"
        }
        retained_alias_titles = {
            str(_mapping(rows_by_id.get(str(item.get("row_id") or ""))).get("canonical_title") or "")
            for item in classifications
            if item.get("classification") == "generic_replica"
        }
        published_policy = dict(policy_block)
        published_policy["mi355_sensitive_rules"] = [
            rule for rule in policy_block.get("mi355_sensitive_rules") or []
            if str(_mapping(rule).get("title") or "") in retained_sensitive_titles
        ]
        published_policy["generic_alias_rules"] = [
            rule for rule in policy_block.get("generic_alias_rules") or []
            if (
                str(_mapping(rule).get("health_group_id") or "") in set(health_ids)
                if policy_block.get("generic_alias_match_policy")
                else str(_mapping(rule).get("title") or "") in retained_alias_titles
            )
        ]
        published_matrix = {**matrix, "summary": published_summary, "best_hardware_policy": published_policy}
        return published_matrix, published_summary, True

    def matrix_cell_stats(self, matrix: dict[str, Any]) -> dict[str, Any]:
        architectures = [a.get("id") for a in matrix.get("architectures") or [] if a.get("id")]
        rows = matrix.get("rows") or []
        stats: dict[str, Any] = {
            "unique_groups": len(rows),
            "architecture_count": len(architectures),
            "hardware_cells": 0,
            "latest_matched_cells": 0,
            "passing_cells": 0,
            "failing_cells": 0,
            "waiting_cells": 0,
            "unknown_cells": 0,
            "fully_shared_groups": 0,
            "single_arch_groups": 0,
            "multi_variant_cells": 0,
            "attention_families": 0,
            "by_arch": {
                arch: {"total": 0, "matched": 0, "passing": 0, "failing": 0, "waiting": 0, "unknown": 0}
                for arch in architectures
            },
        }

        for row in rows:
            row_coverage = 0
            row_nightly = 0
            row_attention = False
            for arch in architectures:
                cell = ((row.get("cells") or {}).get(arch) or {})
                if not cell.get("exists"):
                    continue
                row_coverage += 1
                stats["hardware_cells"] += 1
                stats["by_arch"][arch]["total"] += 1

                raw_variant_count = cell.get("raw_variant_count", cell.get("variant_count", 0))
                if raw_variant_count > 1:
                    stats["multi_variant_cells"] += 1

                if cell.get("latest_matched"):
                    row_nightly += 1
                    stats["latest_matched_cells"] += 1
                    stats["by_arch"][arch]["matched"] += 1
                else:
                    row_attention = True

                state = cell.get("latest_state")
                if state == "passed":
                    stats["passing_cells"] += 1
                    stats["by_arch"][arch]["passing"] += 1
                elif state in AMD_FAILURE_STATES:
                    row_attention = True
                    stats["failing_cells"] += 1
                    stats["by_arch"][arch]["failing"] += 1
                elif state in AMD_WAITING_STATES:
                    row_attention = True
                    stats["waiting_cells"] += 1
                    stats["by_arch"][arch]["waiting"] += 1
                else:
                    stats["unknown_cells"] += 1
                    stats["by_arch"][arch]["unknown"] += 1

            if row_coverage == len(architectures):
                stats["fully_shared_groups"] += 1
            if row_coverage == 1:
                stats["single_arch_groups"] += 1
            if row_attention:
                stats["attention_families"] += 1
            if row.get("coverage_count") != row_coverage:
                self.error(
                    "matrix-row-coverage",
                    f"{row.get('title')} coverage_count={row.get('coverage_count')} but cells imply {row_coverage}",
                    "data/vllm/ci/amd_test_matrix.json",
                )
            if row.get("nightly_coverage_count") != row_nightly:
                self.error(
                    "matrix-row-nightly-coverage",
                    f"{row.get('title')} nightly_coverage_count={row.get('nightly_coverage_count')} but cells imply {row_nightly}",
                    "data/vllm/ci/amd_test_matrix.json",
                )
        return stats

    def matrix_health_policy_stats(
        self,
        rows: list[dict[str, Any]],
        *,
        reduce_duplicates: bool,
        ignore_mi355_only: bool,
    ) -> dict[str, Any]:
        components: dict[str, list[dict[str, Any]]] = {}
        for index, row in enumerate(rows):
            group_id = str(
                row.get("duplicate_group_id")
                or row.get("id")
                or f"legacy-row-{index}"
            )
            components.setdefault(group_id, []).append(row)

        if reduce_duplicates:
            candidates = [
                (members, members)
                for members in components.values()
            ]
        else:
            candidates = [
                ([row], components[str(
                    row.get("duplicate_group_id")
                    or row.get("id")
                    or f"legacy-row-{index}"
                )])
                for index, row in enumerate(rows)
            ]

        def cells(
            selected_rows: list[dict[str, Any]],
            architectures: set[str],
        ) -> list[dict[str, Any]]:
            return [
                cell
                for row in selected_rows
                for arch, cell in (row.get("cells") or {}).items()
                if arch in architectures and cell.get("exists")
            ]

        counts = {
            "passing_groups": 0,
            "failed_only_groups": 0,
            "mixed_groups": 0,
            "waiting_groups": 0,
            "unknown_groups": 0,
            "ignored_mi355_only_groups": 0,
            "inherited_mi355_groups": 0,
        }
        core_architectures = {"mi250", "mi300", "mi325"}
        for candidate_rows, component_rows in candidates:
            candidate_core = cells(candidate_rows, core_architectures)
            candidate_mi355 = cells(candidate_rows, {"mi355"})
            component_core = cells(component_rows, core_architectures)
            if candidate_core:
                signal_cells = candidate_core
                if candidate_mi355:
                    counts["inherited_mi355_groups"] += 1
            elif component_core:
                signal_cells = component_core
                counts["inherited_mi355_groups"] += 1
            elif ignore_mi355_only:
                counts["ignored_mi355_only_groups"] += 1
                continue
            else:
                signal_cells = candidate_mi355

            states = {
                str(cell.get("latest_state") or "").casefold()
                for cell in signal_cells
            }
            has_pass = "passed" in states
            has_incident = bool(states & AMD_FAILURE_STATES)
            if has_pass and has_incident:
                counts["mixed_groups"] += 1
            elif has_pass:
                counts["passing_groups"] += 1
            elif has_incident:
                counts["failed_only_groups"] += 1
            elif states & AMD_WAITING_STATES:
                counts["waiting_groups"] += 1
            else:
                counts["unknown_groups"] += 1

        counts["failing_groups"] = (
            counts["failed_only_groups"] + counts["mixed_groups"]
        )
        counts["resolved_groups"] = (
            counts["passing_groups"] + counts["failing_groups"]
        )
        counts["included_groups"] = (
            counts["resolved_groups"]
            + counts["waiting_groups"]
            + counts["unknown_groups"]
        )
        counts["pass_percentage"] = round(
            counts["passing_groups"] / counts["resolved_groups"] * 100,
            1,
        ) if counts["resolved_groups"] else None
        counts["reduce_duplicates"] = reduce_duplicates
        counts["ignore_mi355_only"] = ignore_mi355_only
        return counts

    def audit_execution_alias_rules(
        self,
        policy: dict[str, Any],
        rows: list[dict[str, Any]],
        groups: dict[str, dict[str, Any]],
        relpath: str,
    ) -> None:
        """Require concrete execution proof for every dynamic alias merge."""
        from vllm.collect_amd_test_matrix import (
            GENERIC_EXECUTION_ALIAS_POLICY,
            GENERIC_EXECUTION_ALIAS_REASON,
            _mi355_sensitive_reason,
            command_fingerprint,
            execution_fingerprint,
        )

        def reject(message: str) -> None:
            self.error("matrix-best-hardware-policy-rules", message, relpath)

        if policy.get("generic_alias_match_policy") != GENERIC_EXECUTION_ALIAS_POLICY:
            reject("unsupported generic-alias execution policy")
            return
        rules = policy.get("generic_alias_rules")
        if not isinstance(rules, list) or any(not isinstance(rule, dict) for rule in rules):
            reject("generic execution aliases must be an array of rule objects")
            return
        rows_by_id = {row.get("id"): row for row in rows}
        classifications = {
            item.get("row_id"): item
            for item in _rows(policy.get("mi355_classification"))
        }
        for row in rows:
            evidence = row.get("execution_identity")
            if isinstance(evidence, dict) and (
                not isinstance(evidence.get("commands"), list)
                or json.loads(command_fingerprint(evidence)) != row.get("commands")
            ):
                reject(f"execution evidence disagrees with commands for {row.get('id')}")
            classification = classifications.get(row.get("id"))
            if classification is None:
                continue
            sensitive_reason = _mi355_sensitive_reason(row)
            expected = "separate_gate" if sensitive_reason else "generic_replica"
            if classification.get("classification") != expected or (
                sensitive_reason and classification.get("reason") != sensitive_reason
            ):
                reject(f"MI355 execution policy disagrees with classification for {row.get('id')}")

        seen = set()
        for rule in rules:
            group_id = rule.get("health_group_id")
            if not isinstance(group_id, str) or group_id in seen or group_id not in groups:
                reject("generic execution aliases must reference unique existing groups")
                continue
            seen.add(group_id)
            group = groups[group_id]
            fingerprints = set()
            for member in _rows(group.get("members")):
                row = rows_by_id.get(member.get("row_id"), {})
                fingerprints.add(execution_fingerprint(row, str(member.get("architecture") or "")))
            architectures = set(group.get("architectures") or [])
            if (
                not fingerprints
                or None in fingerprints
                or not isinstance(rule.get("execution_fingerprint"), str)
                or fingerprints != {rule.get("execution_fingerprint")}
                or not isinstance(rule.get("row_ids"), list)
                or any(not isinstance(row_id, str) for row_id in rule["row_ids"])
                or rule.get("row_ids") != group.get("member_row_ids")
                or len(set(rule.get("row_ids") or [])) < 2
                or rule.get("title") != group.get("title")
                or rule.get("reason") != GENERIC_EXECUTION_ALIAS_REASON
                or group.get("classification_reason") != GENERIC_EXECUTION_ALIAS_REASON
                or group.get("gate_kind") != "generic_best_hardware"
                or "mi355" not in architectures
                or not architectures & {"mi250", "mi300", "mi325"}
            ):
                reject(f"generic alias group {group_id!r} lacks matching execution evidence")
        expected_groups = {
            group_id for group_id, group in groups.items()
            if group.get("classification_reason") == GENERIC_EXECUTION_ALIAS_REASON
        }
        if seen != expected_groups:
            reject("generic execution aliases do not exactly cover their materialized groups")

    def audit_best_hardware_health_groups(
        self,
        matrix: dict[str, Any],
        rows: list[dict[str, Any]],
        summary: dict[str, Any],
    ) -> dict[str, Any]:
        """Reconcile the best-hardware test-group inventory with every matrix cell."""
        relpath = "data/vllm/ci/amd_test_matrix.json"
        health_policies = _mapping(summary.get("health_policies"))
        raw_groups = matrix.get("health_groups")
        raw_policy = matrix.get("best_hardware_policy")
        raw_summary = health_policies.get("best_hardware")
        contract_present = any(
            value is not None for value in (raw_groups, raw_policy, raw_summary)
        )
        if not contract_present:
            return {"available": False}
        if not isinstance(raw_groups, list):
            self.error(
                "matrix-best-hardware-schema",
                "health_groups must be an array",
                relpath,
            )
        if not isinstance(raw_policy, dict):
            self.error(
                "matrix-best-hardware-schema",
                "best_hardware_policy must be an object",
                relpath,
            )
        if not isinstance(raw_summary, dict):
            self.error(
                "matrix-best-hardware-schema",
                "summary.health_policies.best_hardware must be an object",
                relpath,
            )
        if not all(
            isinstance(value, expected)
            for value, expected in (
                (raw_groups, list),
                (raw_policy, dict),
                (raw_summary, dict),
            )
        ):
            return {"available": False}

        groups: list[Any] = raw_groups
        policy: dict[str, Any] = raw_policy
        best_summary: dict[str, Any] = raw_summary
        row_by_id: dict[str, dict[str, Any]] = {}
        expected_cells: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
        for raw_row in rows:
            row = _mapping(raw_row)
            row_id = row.get("id")
            if not isinstance(row_id, str) or not row_id:
                self.error(
                    "matrix-best-hardware-row-id",
                    "every matrix row must have a non-empty ID",
                    relpath,
                )
                continue
            if row_id in row_by_id:
                self.error(
                    "matrix-best-hardware-row-id",
                    f"duplicate matrix row ID {row_id}",
                    relpath,
                )
            row_by_id[row_id] = row
            for arch, raw_cell in _mapping(row.get("cells")).items():
                cell = _mapping(raw_cell)
                if cell.get("exists"):
                    expected_cells[(row_id, str(arch))] = (row, cell)

        allowed_statuses = {"passing", "failed", "waiting", "unknown"}
        allowed_kinds = {"generic_best_hardware", "mi355_sensitive"}
        group_by_id: dict[str, dict[str, Any]] = {}
        ownership: dict[tuple[str, str], list[str]] = {}
        observed_statuses = {status: 0 for status in allowed_statuses}
        observed_kinds = {kind: 0 for kind in allowed_kinds}

        def expected_status(states: list[str]) -> str:
            normalized = {str(state or "").casefold() for state in states}
            if "passed" in normalized:
                return "passing"
            if normalized & AMD_FAILURE_STATES:
                return "failed"
            if normalized & AMD_WAITING_STATES:
                return "waiting"
            return "unknown"

        for index, raw_group in enumerate(groups):
            if not isinstance(raw_group, dict):
                self.error(
                    "matrix-best-hardware-group-shape",
                    f"health_groups[{index}] must be an object",
                    relpath,
                )
                continue
            group = raw_group
            group_id = group.get("id")
            title = group.get("title")
            status = group.get("status")
            gate_kind = group.get("gate_kind")
            reason = group.get("classification_reason")
            members = group.get("members")
            if not isinstance(group_id, str) or not group_id:
                self.error(
                    "matrix-best-hardware-group-shape",
                    f"health_groups[{index}] has no non-empty ID",
                    relpath,
                )
                continue
            if group_id in group_by_id:
                self.error(
                    "matrix-best-hardware-group-id",
                    f"duplicate health-group ID {group_id}",
                    relpath,
                )
            group_by_id[group_id] = group
            if not isinstance(title, str) or not title.strip():
                self.error(
                    "matrix-best-hardware-group-shape",
                    f"health group {group_id} has no title",
                    relpath,
                )
            if status not in allowed_statuses:
                self.error(
                    "matrix-best-hardware-status",
                    f"health group {group_id} has invalid status {status!r}",
                    relpath,
                )
            else:
                observed_statuses[status] += 1
            if gate_kind not in allowed_kinds:
                self.error(
                    "matrix-best-hardware-gate-kind",
                    f"health group {group_id} has invalid gate_kind {gate_kind!r}",
                    relpath,
                )
            else:
                observed_kinds[gate_kind] += 1
            if not isinstance(reason, str) or not reason.strip():
                self.error(
                    "matrix-best-hardware-reason",
                    f"health group {group_id} has no classification reason",
                    relpath,
                )
            if not isinstance(members, list) or not members:
                self.error(
                    "matrix-best-hardware-member-shape",
                    f"health group {group_id} must own at least one member",
                    relpath,
                )
                continue

            member_keys: list[tuple[str, str]] = []
            member_states: list[str] = []
            for member_index, raw_member in enumerate(members):
                if not isinstance(raw_member, dict):
                    self.error(
                        "matrix-best-hardware-member-shape",
                        f"health group {group_id} member {member_index} is not an object",
                        relpath,
                    )
                    continue
                member = raw_member
                row_id = member.get("row_id")
                arch = member.get("architecture")
                if not isinstance(row_id, str) or not isinstance(arch, str):
                    self.error(
                        "matrix-best-hardware-member-shape",
                        f"health group {group_id} member {member_index} lacks row_id or architecture",
                        relpath,
                    )
                    continue
                key = (row_id, arch)
                member_keys.append(key)
                ownership.setdefault(key, []).append(group_id)
                source = expected_cells.get(key)
                if source is None:
                    self.error(
                        "matrix-best-hardware-cell-ownership",
                        f"health group {group_id} owns nonexistent cell {row_id}/{arch}",
                        relpath,
                    )
                    continue
                row, cell = source
                member_state = member.get("state")
                member_states.append(str(member_state or ""))
                if member_state != cell.get("latest_state"):
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} state does not match its matrix cell",
                        relpath,
                    )
                if member.get("latest_matched") is not bool(cell.get("latest_matched")):
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} latest_matched does not match its matrix cell",
                        relpath,
                    )
                if member.get("url") != cell.get("latest_url"):
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} URL does not match its matrix cell",
                        relpath,
                    )
                if member.get("latest_url") != cell.get("latest_url"):
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} latest_url does not match its matrix cell",
                        relpath,
                    )
                if member.get("build_number") != cell.get("latest_build_number"):
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} build number does not match its matrix cell",
                        relpath,
                    )
                if member.get("label") != cell.get("primary_label"):
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} label does not match its matrix cell",
                        relpath,
                    )
                if member.get("title") != row.get("title"):
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} title does not match its matrix row",
                        relpath,
                    )
                if member.get("command_fingerprint") != row.get("command_fingerprint"):
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} command fingerprint does not match its row",
                        relpath,
                    )
                commands = member.get("commands")
                if not isinstance(commands, list) or commands != (row.get("commands") or []):
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} commands do not match its row",
                        relpath,
                    )
                matrix_source = _mapping(matrix.get("source"))
                if matrix_source.get("pipeline") == "ci":
                    source_commit = str(matrix_source.get("commit_sha") or "")
                    source_prefix = f"https://github.com/vllm-project/vllm/blob/{source_commit}/"
                    source_urls = set()
                    source_valid = bool(FULL_COMMIT_SHA_RE.fullmatch(source_commit))
                    for variant in _rows(cell.get("variants")):
                        entries = _rows(_mapping(variant).get("entries")) or [variant]
                        for raw_entry in entries:
                            entry = _mapping(raw_entry)
                            definition_id = str(entry.get("definition_id") or "")
                            path, separator, key = definition_id.partition("#")
                            exact_url = source_prefix + path
                            valid_path = bool(
                                re.fullmatch(r"\.buildkite/test_areas/[^/#?]+\.yaml", path)
                            )
                            if (
                                not separator
                                or not key
                                or not valid_path
                                or entry.get("source_url") != exact_url
                            ):
                                source_valid = False
                            source_urls.add(exact_url)
                    source_valid = (
                        source_valid
                        and bool(source_urls)
                        and member.get("source_url") in source_urls
                        and member.get("source_urls") == sorted(source_urls)
                    )
                    for raw_variant in _rows(member.get("variants")):
                        variant = _mapping(raw_variant)
                        path, separator, key = str(variant.get("definition_id") or "").partition(
                            "#"
                        )
                        if (
                            not separator
                            or not key
                            or variant.get("source_url") != source_prefix + path
                            or variant.get("source_url") not in source_urls
                        ):
                            source_valid = False
                else:
                    # Standalone historical fixtures retain their single-file
                    # source contract. Current publications require main CI.
                    source_valid = isinstance(member.get("source_url"), str) and member.get(
                        "source_url"
                    ) == matrix_source.get("yaml_url")
                if not source_valid:
                    self.error(
                        "matrix-best-hardware-member-source",
                        f"member {row_id}/{arch} lacks its exact commit-pinned definition sources",
                        relpath,
                    )
                agent_pools = member.get("agent_pools")
                if (
                    not isinstance(agent_pools, list)
                    or not agent_pools
                    or any(not isinstance(pool, str) or not pool for pool in agent_pools)
                ):
                    self.error(
                        "matrix-best-hardware-member-shape",
                        f"member {row_id}/{arch} has invalid agent_pools",
                        relpath,
                    )
                elif member.get("agent_pool") != ", ".join(agent_pools):
                    self.error(
                        "matrix-best-hardware-member-shape",
                        f"member {row_id}/{arch} agent_pool does not reconcile with agent_pools",
                        relpath,
                    )
                variants = member.get("variants")
                if not isinstance(variants, list) or not variants:
                    self.error(
                        "matrix-best-hardware-member-shape",
                        f"member {row_id}/{arch} variants must be a non-empty array",
                        relpath,
                    )
                else:
                    required_variant_keys = {
                        "label",
                        "agent_pool",
                        "optional",
                        "parallelism",
                        "state",
                        "url",
                    }
                    for variant_index, variant in enumerate(variants):
                        if (
                            not isinstance(variant, dict)
                            or not required_variant_keys <= set(variant)
                        ):
                            self.error(
                                "matrix-best-hardware-member-shape",
                                f"member {row_id}/{arch} variant {variant_index} has an invalid shape",
                                relpath,
                            )

            expected_member_rows = sorted({row_id for row_id, _ in member_keys})
            if sorted(group.get("member_row_ids") or []) != expected_member_rows:
                self.error(
                    "matrix-best-hardware-group-source",
                    f"health group {group_id} member_row_ids do not reconcile",
                    relpath,
                )
            expected_arches = sorted({arch for _, arch in member_keys})
            if sorted(group.get("architectures") or []) != expected_arches:
                self.error(
                    "matrix-best-hardware-group-source",
                    f"health group {group_id} architectures do not reconcile",
                    relpath,
                )
            calculated_status = expected_status(member_states)
            if status in allowed_statuses and status != calculated_status:
                self.error(
                    "matrix-best-hardware-status",
                    f"health group {group_id} status={status} but members imply {calculated_status}",
                    relpath,
                )
            if group.get("is_passing") is not (calculated_status == "passing"):
                self.error(
                    "matrix-best-hardware-status",
                    f"health group {group_id} is_passing disagrees with its members",
                    relpath,
                )
            if gate_kind == "mi355_sensitive" and (
                len(member_keys) != 1 or member_keys[0][1] != "mi355"
            ):
                self.error(
                    "matrix-best-hardware-sensitive-scope",
                    f"MI355-sensitive group {group_id} must own exactly one MI355 cell",
                    relpath,
                )

        missing_cells = sorted(set(expected_cells) - set(ownership))
        extra_cells = sorted(set(ownership) - set(expected_cells))
        duplicate_cells = sorted(
            key for key, owners in ownership.items() if len(owners) != 1
        )
        if missing_cells or extra_cells or duplicate_cells:
            self.error(
                "matrix-best-hardware-cell-ownership",
                (
                    "health groups must own every matrix cell exactly once; "
                    f"missing={len(missing_cells)}, extra={len(extra_cells)}, "
                    f"duplicate={len(duplicate_cells)}"
                ),
                relpath,
                context={
                    "missing": missing_cells,
                    "extra": extra_cells,
                    "duplicate": duplicate_cells,
                },
            )

        for key, (row, _) in expected_cells.items():
            group_ids = ownership.get(key) or []
            expected_group_id = group_ids[0] if len(group_ids) == 1 else None
            memberships = _mapping(row.get("health_memberships"))
            if memberships.get(key[1]) != expected_group_id:
                self.error(
                    "matrix-best-hardware-backref",
                    f"matrix row {key[0]} has an invalid {key[1]} health membership",
                    relpath,
                )

        expected_counts = {
            "health_group_count": len(group_by_id),
            "included_groups": len(group_by_id),
            "passing_groups": observed_statuses["passing"],
            "failed_only_groups": observed_statuses["failed"],
            "mixed_groups": 0,
            "failing_groups": observed_statuses["failed"],
            "waiting_groups": observed_statuses["waiting"],
            "unknown_groups": observed_statuses["unknown"],
            "resolved_groups": (
                observed_statuses["passing"] + observed_statuses["failed"]
            ),
            "generic_groups": observed_kinds["generic_best_hardware"],
            "generic_group_count": observed_kinds["generic_best_hardware"],
            "mi355_sensitive_groups": observed_kinds["mi355_sensitive"],
            "mi355_sensitive_group_count": observed_kinds["mi355_sensitive"],
        }
        for field_name, expected in expected_counts.items():
            if best_summary.get(field_name) != expected:
                self.error(
                    "matrix-best-hardware-summary",
                    f"best_hardware.{field_name}={best_summary.get(field_name)} but groups imply {expected}",
                    relpath,
                )
        if summary.get("health_group_count") != len(group_by_id):
            self.error(
                "matrix-best-hardware-summary",
                f"summary.health_group_count={summary.get('health_group_count')} but {len(group_by_id)} groups are published",
                relpath,
            )
        expected_percentage = (
            round(observed_statuses["passing"] / len(group_by_id) * 100, 1)
            if group_by_id
            else None
        )
        if best_summary.get("pass_percentage") != expected_percentage:
            self.error(
                "matrix-best-hardware-summary",
                f"best_hardware.pass_percentage={best_summary.get('pass_percentage')} but groups imply {expected_percentage}",
                relpath,
            )
        published_group_ids = [
            group.get("id") for group in groups if isinstance(group, dict)
        ]
        if best_summary.get("group_ids") != published_group_ids:
            self.error(
                "matrix-best-hardware-summary",
                "best_hardware.group_ids do not match the published group order",
                relpath,
            )

        classifications = policy.get("mi355_classification")
        if not isinstance(classifications, list):
            self.error(
                "matrix-best-hardware-classification",
                "best_hardware_policy.mi355_classification must be an array",
                relpath,
            )
            classifications = []
        classification_by_cell: dict[tuple[str, str], dict[str, Any]] = {}
        allowed_classifications = {"separate_gate", "generic_replica"}
        for index, raw_classification in enumerate(classifications):
            if not isinstance(raw_classification, dict):
                self.error(
                    "matrix-best-hardware-classification",
                    f"MI355 classification {index} is not an object",
                    relpath,
                )
                continue
            classification = raw_classification
            key = (str(classification.get("row_id") or ""), "mi355")
            if key in classification_by_cell:
                self.error(
                    "matrix-best-hardware-classification",
                    f"duplicate MI355 classification for {key[0]}",
                    relpath,
                )
            classification_by_cell[key] = classification
            classification_kind = classification.get("classification")
            if classification_kind not in allowed_classifications:
                self.error(
                    "matrix-best-hardware-classification",
                    f"MI355 classification {index} has invalid kind {classification_kind!r}",
                    relpath,
                )
            group_id = classification.get("health_group_id")
            group = group_by_id.get(group_id)
            if group is None or group_id not in ownership.get(key, []):
                self.error(
                    "matrix-best-hardware-classification",
                    f"MI355 classification {index} does not reference its owning gate",
                    relpath,
                )
                continue
            expected_kind = (
                "separate_gate"
                if group.get("gate_kind") == "mi355_sensitive"
                else "generic_replica"
            )
            if classification_kind != expected_kind:
                self.error(
                    "matrix-best-hardware-classification",
                    f"MI355 classification {index} disagrees with gate {group_id}",
                    relpath,
                )
            source = expected_cells.get(key)
            if source:
                row, cell = source
                if classification.get("title") != row.get("title"):
                    self.error(
                        "matrix-best-hardware-classification",
                        f"MI355 classification {index} title does not match its row",
                        relpath,
                    )
                if classification.get("label") != cell.get("primary_label"):
                    self.error(
                        "matrix-best-hardware-classification",
                        f"MI355 classification {index} label does not match its cell",
                        relpath,
                    )
            if classification.get("reason") != group.get("classification_reason"):
                self.error(
                    "matrix-best-hardware-classification",
                    f"MI355 classification {index} reason does not match its gate",
                    relpath,
                )

        expected_mi355_cells = {
            key for key in expected_cells if key[1] == "mi355"
        }
        if set(classification_by_cell) != expected_mi355_cells:
            self.error(
                "matrix-best-hardware-classification",
                (
                    "MI355 classification must cover every MI355 matrix cell exactly "
                    f"once; expected={len(expected_mi355_cells)}, "
                    f"published={len(classification_by_cell)}"
                ),
                relpath,
            )
        separate_count = sum(
            row.get("classification") == "separate_gate"
            for row in classification_by_cell.values()
        )
        if separate_count != observed_kinds["mi355_sensitive"]:
            self.error(
                "matrix-best-hardware-classification",
                f"{separate_count} separate MI355 classifications do not reconcile with {observed_kinds['mi355_sensitive']} sensitive gates",
                relpath,
            )

        for rule in policy.get("mi355_sensitive_rule_diagnostics") or []:
            self.warning(
                "matrix-mi355-sensitive-rule-unmatched",
                f"MI355-sensitive rule {_mapping(rule).get('definition_id')} matches no MI355 definition",
                relpath,
            )

        raw_sensitive_rules = policy.get("mi355_sensitive_rules")
        raw_alias_rules = policy.get("generic_alias_rules")
        if not isinstance(raw_sensitive_rules, list) or not isinstance(
            raw_alias_rules, list
        ):
            self.error(
                "matrix-best-hardware-policy-rules",
                "best-hardware policy must publish sensitive and generic-alias rule arrays",
                relpath,
            )
        else:
            sensitive_rules = {
                str(rule.get("title") or ""): str(rule.get("reason") or "")
                for rule in raw_sensitive_rules
                if isinstance(rule, dict)
            }
            if (
                len(sensitive_rules) != len(raw_sensitive_rules)
                or any(not title or not reason for title, reason in sensitive_rules.items())
            ):
                self.error(
                    "matrix-best-hardware-policy-rules",
                    "MI355-sensitive rules must have unique non-empty titles and reasons",
                    relpath,
                )
            materialized_sensitive_titles = {
                str(expected_cells[key][0].get("canonical_title") or "")
                for key, classification in classification_by_cell.items()
                if classification.get("classification") == "separate_gate"
                and key in expected_cells
            }
            if set(sensitive_rules) != materialized_sensitive_titles:
                self.error(
                    "matrix-best-hardware-policy-rules",
                    "published MI355-sensitive rules do not exactly match the separate test groups",
                    relpath,
                    context={
                        "rules": sorted(sensitive_rules),
                        "materialized": sorted(materialized_sensitive_titles),
                    },
                )

            if policy.get("generic_alias_match_policy") is not None:
                self.audit_execution_alias_rules(policy, rows, group_by_id, relpath)
                # Execution rules use group IDs, allowing distinct families to
                # share a display title and surviving labels that change.
                raw_alias_rules = []
            alias_rules = {
                str(rule.get("title") or ""): str(rule.get("reason") or "")
                for rule in raw_alias_rules
                if isinstance(rule, dict)
            }
            if (
                len(alias_rules) != len(raw_alias_rules)
                or any(not title or not reason for title, reason in alias_rules.items())
            ):
                self.error(
                    "matrix-best-hardware-policy-rules",
                    "generic alias rules must have unique non-empty titles and reasons",
                    relpath,
                )
            for alias_title, alias_reason in alias_rules.items():
                matches = [
                    (key, classification)
                    for key, classification in classification_by_cell.items()
                    if key in expected_cells
                    and expected_cells[key][0].get("canonical_title") == alias_title
                ]
                valid = len(matches) == 1
                if valid:
                    _, classification = matches[0]
                    group = group_by_id.get(classification.get("health_group_id"), {})
                    architectures = set(group.get("architectures") or [])
                    valid = (
                        classification.get("classification") == "generic_replica"
                        and "mi355" in architectures
                        and bool(architectures & {"mi250", "mi300", "mi325"})
                        and group.get("classification_reason") == alias_reason
                    )
                if not valid:
                    self.error(
                        "matrix-best-hardware-policy-rules",
                        f"generic alias {alias_title!r} did not collapse into a core best-hardware family",
                        relpath,
                    )

        return {
            "available": True,
            "health_groups": len(group_by_id),
            "passing_groups": observed_statuses["passing"],
            "failing_groups": observed_statuses["failed"],
            "waiting_groups": observed_statuses["waiting"],
            "unknown_groups": observed_statuses["unknown"],
            "generic_groups": observed_kinds["generic_best_hardware"],
            "mi355_sensitive_groups": observed_kinds["mi355_sensitive"],
            "classified_mi355_cells": len(classification_by_cell),
            "owned_hardware_cells": len(ownership),
            "pass_percentage": expected_percentage,
        }

    def audit_amd_matrix(self, *, validate_analytics: bool = True) -> None:
        matrix = self.load_json("data/vllm/ci/amd_test_matrix.json", {})
        if not isinstance(matrix, dict):
            return
        raw_rows = matrix.get("rows")
        if not isinstance(raw_rows, list) or any(
            not isinstance(row, dict) for row in raw_rows
        ):
            self.error(
                "matrix-row-schema",
                "amd_test_matrix.json rows must be an array of objects",
                "data/vllm/ci/amd_test_matrix.json",
            )
            return
        stats = self.matrix_cell_stats(matrix)
        matrix, summary, incomplete_detail = self.amd_matrix_audit_view(
            matrix,
            stats,
        )
        rows = matrix.get("rows") or []
        if not rows and not incomplete_detail:
            self.error("matrix-empty", "amd_test_matrix.json has no rows")
            return

        for key in (
            "unique_groups",
            "architecture_count",
            "hardware_cells",
            "latest_matched_cells",
            "passing_cells",
            "failing_cells",
            "waiting_cells",
            "unknown_cells",
            "fully_shared_groups",
            "single_arch_groups",
            "multi_variant_cells",
        ):
            if summary.get(key) != stats[key]:
                self.error(
                    "matrix-summary",
                    f"summary.{key}={summary.get(key)} but rows imply {stats[key]}",
                    "data/vllm/ci/amd_test_matrix.json",
                )

        health_policies = summary.get("health_policies") or {}
        if health_policies:
            row_by_id = {row.get("id"): row for row in rows}
            group_ids = {
                row.get("duplicate_group_id")
                for row in rows
                if row.get("duplicate_group_id")
            }
            duplicate_groups = matrix.get("duplicate_groups") or []
            duplicate_rows = 0
            for group in duplicate_groups:
                member_ids = group.get("member_ids") or []
                duplicate_rows += len(member_ids)
                members = [row_by_id.get(member_id) for member_id in member_ids]
                if len(member_ids) < 2 or any(member is None for member in members):
                    self.error(
                        "matrix-duplicate-members",
                        f"duplicate group {group.get('id')} has invalid members",
                        "data/vllm/ci/amd_test_matrix.json",
                    )
                    continue
                fingerprints = {
                    member.get("command_fingerprint")
                    for member in members
                    if member
                }
                if len(fingerprints) != 1:
                    self.error(
                        "matrix-duplicate-commands",
                        f"duplicate group {group.get('id')} spans command fingerprints",
                        "data/vllm/ci/amd_test_matrix.json",
                    )
                if any(
                    len(str(match.get("shared_substring") or "")) < 2
                    for match in group.get("pair_matches") or []
                ):
                    self.error(
                        "matrix-duplicate-title-rule",
                        f"duplicate group {group.get('id')} contains a title match shorter than 2",
                        "data/vllm/ci/amd_test_matrix.json",
                    )

            expected_summary = {
                "definition_rows": len(rows),
                "reduced_unique_groups": len(group_ids),
                "duplicate_clusters": len(duplicate_groups),
                "duplicate_definition_rows": duplicate_rows,
            }
            for key, expected in expected_summary.items():
                if summary.get(key) != expected:
                    self.error(
                        "matrix-unique-summary",
                        f"summary.{key}={summary.get(key)} but rows imply {expected}",
                        "data/vllm/ci/amd_test_matrix.json",
                    )

            policy_specs = {
                "reduced_ignore_mi355": (True, True),
                "reduced_include_mi355": (True, False),
                "definitions_ignore_mi355": (False, True),
                "definitions_include_mi355": (False, False),
            }
            for key, flags in policy_specs.items():
                expected = self.matrix_health_policy_stats(
                    rows,
                    reduce_duplicates=flags[0],
                    ignore_mi355_only=flags[1],
                )
                if health_policies.get(key) != expected:
                    self.error(
                        "matrix-health-policy",
                        f"summary.health_policies.{key} does not reconcile with matrix rows",
                        "data/vllm/ci/amd_test_matrix.json",
                    )

        best_hardware_metrics = self.audit_best_hardware_health_groups(
            matrix,
            rows,
            summary,
        )
        if incomplete_detail:
            best_hardware_metrics = {
                **best_hardware_metrics,
                "available": False,
                "details_complete": False,
            }

        source = matrix.get("source") or {}
        source_build = source.get("latest_build_number")
        commit = str(source.get("commit_sha") or "")
        runtime_commit = str(source.get("runtime_source_commit_sha") or "")
        if source.get("pipeline") != "ci" or source.get("definition_source") != "main_ci_inline_and_native_amd" or source.get("job_scope") != "amd_gpu" or source.get("hardware_scope") != "amd_mi_gpu" or not FULL_COMMIT_SHA_RE.fullmatch(commit) or (source_build and runtime_commit != commit):
            self.error("matrix-current-source", "AMD matrix must expand main ci definitions at the exact observed nightly commit", "data/vllm/ci/amd_test_matrix.json")
        if any(not is_mi_hardware(arch) for arch in stats["by_arch"]):
            self.error("matrix-current-source", "AMD matrix includes an architecture outside the current MI GPU inventory", "data/vllm/ci/amd_test_matrix.json")
        analytics = (
            self.load_json("data/vllm/ci/analytics.json", {})
            if validate_analytics else {}
        )
        health = self.load_json("data/vllm/ci/ci_health.json", {})
        analytics_build = _ci_analytics_test_signal_build(analytics, health, "amd").get("number")
        health_build = ((health.get("amd") or {}).get("latest_build") or {}).get("build_number")
        if _rows(_mapping(analytics.get("ci")).get("builds")) and source_build != analytics_build:
            self.report_cross_surface_build_mismatch(
                "matrix-analytics-build",
                f"matrix source build #{source_build} does not match analytics AMD latest #{analytics_build}",
                "data/vllm/ci/amd_test_matrix.json",
                left_surface="ci_core",
                left_build=source_build,
                right_surface="ci_analytics",
                right_build=analytics_build,
                context={"pipeline": "amd"},
            )
        if health_build and source_build != health_build:
            self.error(
                "matrix-health-build",
                f"matrix source build #{source_build} does not match ci_health AMD latest #{health_build}",
                "data/vllm/ci/amd_test_matrix.json",
                context={"pipeline": "amd"},
            )

        arch_counts = {a.get("id"): a for a in matrix.get("architectures") or []}
        for arch, arch_stats in stats["by_arch"].items():
            record = arch_counts.get(arch) or {}
            if not incomplete_detail and record.get("group_count") != arch_stats["total"]:
                self.error(
                    "matrix-arch-group-count",
                    f"{arch} group_count={record.get('group_count')} but rows imply {arch_stats['total']}",
                    "data/vllm/ci/amd_test_matrix.json",
                )
            if not incomplete_detail and record.get("nightly_match_count") != arch_stats["matched"]:
                self.error(
                    "matrix-arch-nightly-count",
                    f"{arch} nightly_match_count={record.get('nightly_match_count')} but rows imply {arch_stats['matched']}",
                    "data/vllm/ci/amd_test_matrix.json",
                )
            health_groups = (
                ((health.get("amd") or {}).get("latest_build") or {})
                .get("by_hardware", {})
                .get(arch, {})
                .get("groups")
            )
            # ci_health counts groups observed in the latest build. The matrix
            # total also includes configured cells that were not present in that
            # build, so its like-for-like denominator is the matched cell count.
            observed_groups = arch_stats["matched"]
            if (
                not incomplete_detail
                and health_groups is not None
                and health_groups != observed_groups
            ):
                terminal_observed = observed_groups - arch_stats["waiting"]
                if terminal_observed <= health_groups <= observed_groups:
                    self.warning(
                        "matrix-health-hardware-count-in-progress",
                        f"{arch} matrix matched groups={observed_groups} including "
                        f"{arch_stats['waiting']} waiting cells; ci_health by_hardware "
                        f"currently reports {health_groups} observed terminal groups",
                        "data/vllm/ci/amd_test_matrix.json",
                    )
                else:
                    self.error(
                        "matrix-health-hardware-count",
                        f"{arch} matrix matched groups={observed_groups} but ci_health "
                        f"by_hardware groups={health_groups}",
                        "data/vllm/ci/amd_test_matrix.json",
                    )

        latest_url_build_re = re.compile(r"/builds/(\d+)")

        def exact_current_job_url(url: object) -> bool:
            parsed = urlparse(str(url or ""))
            if parsed.scheme != "https" or parsed.netloc != "buildkite.com":
                return False
            build_path = f"/vllm/ci/builds/{source_build}"
            identifier = r"[A-Za-z0-9_-]+"
            if parsed.path == build_path and parsed.fragment and not parsed.query:
                return bool(re.fullmatch(identifier, parsed.fragment))
            if parsed.path != build_path + "/steps/canvas" or parsed.fragment:
                return False
            query = parse_qs(parsed.query, keep_blank_values=True)
            ids = [key for key in ("jid", "sid") if key in query]
            if len(ids) != 1 or set(query) - {ids[0], "tab"}:
                return False
            values = query[ids[0]]
            return (
                len(values) == 1
                and bool(re.fullmatch(identifier, values[0]))
                and ("tab" not in query or query["tab"] == ["output"])
            )

        stale_urls: list[str] = []
        for row in rows:
            for cell in (row.get("cells") or {}).values():
                if not cell.get("exists"):
                    continue
                candidates = [cell.get("latest_url")]
                for variant in cell.get("variants") or []:
                    candidates.append(variant.get("latest_url"))
                    for entry in variant.get("entries") or []:
                        candidates.append(entry.get("latest_url"))
                for url in candidates:
                    if not url:
                        continue
                    if not exact_current_job_url(url):
                        self.error(
                            "matrix-current-build-link",
                            "AMD matrix runtime links must point to the exact upstream ci nightly",
                            "data/vllm/ci/amd_test_matrix.json",
                        )
                    match = latest_url_build_re.search(str(url))
                    if match and source_build and int(match.group(1)) != int(source_build):
                        stale_urls.append(str(url))
        if stale_urls:
            self.error(
                "matrix-stale-build-link",
                f"{len(stale_urls)} AMD matrix links point at a build other than #{source_build}",
                "data/vllm/ci/amd_test_matrix.json",
            )

        self.report.metrics["amd_matrix"] = {
            **{k: v for k, v in stats.items() if k != "by_arch"},
            "by_arch": stats["by_arch"],
            "latest_build": source_build,
            "details_complete": not incomplete_detail,
            "best_hardware": best_hardware_metrics,
        }


    def _audit_queue_registry(self, scope: dict) -> None:
        path = "data/vllm/ci/queue_timeseries.jsonl"
        registry = _mapping(scope.get("registry"))
        fallback = _mapping(registry.get("fallback"))
        if fallback:
            self.warning(
                "amd-queue-registry-fallback",
                f"ci-infra AMD queue routing was unavailable ({fallback.get('reason')}); "
                f"the queue scope is the registry fetched at {registry.get('fetched_at')}",
                path,
            )
        fetched_at = parse_iso(registry.get("fetched_at"))
        if fetched_at and fetched_at.tzinfo is not None:
            age_hours = (datetime.now(timezone.utc) - fetched_at).total_seconds() / 3600
            if age_hours > AMD_QUEUE_REGISTRY_STALE_HOURS:
                self.warning(
                    "amd-queue-registry-stale",
                    f"AMD queue registry was last fetched from ci-infra {age_hours:.1f}h ago",
                    path,
                )
        for row in registry.get("unrecognized_queues") or []:
            row = _mapping(row)
            self.warning(
                "amd-queue-registry-unrecognized",
                f"ci-infra AMD device {row.get('device')} routes to queue {row.get('queue')}, "
                "which the dashboard cannot map to AMD hardware",
                path,
            )
        unregistered = [
            queue
            for queue in scope.get("unregistered_active_queue_ids") or []
            if amd_gpu_hardware(str(queue)) in TARGET_HARDWARE
        ]
        if unregistered:
            self.warning(
                "amd-queue-unregistered-active",
                "active target-family queues absent from ci-infra routing: " + ", ".join(unregistered),
                path,
            )

    def audit_queue_data(
        self, *, validate_derived: bool = False, require_current_scope: bool = False,
    ) -> None:
        rows = self.load_jsonl("data/vllm/ci/queue_timeseries.jsonl")
        if not rows:
            self.error(
                "queue-history-empty",
                "Queue timeseries must contain at least one valid snapshot",
                "data/vllm/ci/queue_timeseries.jsonl",
            )
            return
        if len(rows) < 2:
            # A new durable branch necessarily starts with one row. Treat that
            # as an honest bootstrap state so the next successful poll can add
            # history instead of deadlocking the producer forever.
            self.warning(
                "queue-history-bootstrap",
                "Queue timeseries contains its first valid snapshot",
                "data/vllm/ci/queue_timeseries.jsonl",
            )
        latest = rows[-1]
        latest_ts = parse_iso(latest.get("ts"))
        if latest_ts and latest_ts.tzinfo is not None:
            age_hours = (datetime.now(timezone.utc) - latest_ts).total_seconds() / 3600
            if age_hours > 6:
                self.warning(
                    "queue-stale",
                    f"latest queue snapshot is {age_hours:.1f}h old",
                    "data/vllm/ci/queue_timeseries.jsonl",
                )
        self._audit_queue_registry(_mapping(latest.get("target_queue_scope")))

        workload_mismatches: list[str] = []
        retired_queue_rows = 0
        previous_ts: datetime | None = None
        for idx, row in enumerate(rows, 1):
            row_ts = parse_iso(row.get("ts"))
            canonical_ts = (
                isinstance(row.get("ts"), str)
                and row["ts"].endswith("Z")
                and row_ts is not None
                and row_ts.tzinfo is not None
                and row_ts.utcoffset() == timedelta(0)
            )
            if not canonical_ts:
                self.error(
                    "queue-timestamp",
                    f"queue_timeseries row {idx} must use a UTC timestamp ending in Z",
                    "data/vllm/ci/queue_timeseries.jsonl",
                )
            elif previous_ts is not None and row_ts <= previous_ts:
                self.error(
                    "queue-timestamp-order",
                    f"queue_timeseries row {idx} is not strictly newer than the prior row",
                    "data/vllm/ci/queue_timeseries.jsonl",
                )
            if canonical_ts:
                previous_ts = row_ts

            queues = row.get("queues")
            if not isinstance(queues, dict):
                self.error(
                    "queue-row-shape",
                    f"queue_timeseries row {idx} queues must be an object",
                    "data/vllm/ci/queue_timeseries.jsonl",
                )
                continue
            if not isinstance(row.get("sources") or row.get("provenance"), dict):
                self.error(
                    "queue-row-provenance",
                    f"queue_timeseries row {idx} must identify its source coverage",
                    "data/vllm/ci/queue_timeseries.jsonl",
                )
            retired_queue_rows += sum(is_mi355b_queue(queue) for queue in queues)
            total_waiting = 0
            total_running = 0
            for queue, queue_row in queues.items():
                if not isinstance(queue, str) or not isinstance(queue_row, dict):
                    self.error(
                        "queue-row-shape",
                        f"queue_timeseries row {idx} contains an invalid queue entry",
                        "data/vllm/ci/queue_timeseries.jsonl",
                    )
                    continue
                for count_name in ("waiting", "running"):
                    count = queue_row.get(count_name)
                    if (
                        not isinstance(count, int)
                        or isinstance(count, bool)
                        or count < 0
                    ):
                        self.error(
                            "queue-count-shape",
                            f"row {idx} {queue}.{count_name} must be a non-negative integer",
                            "data/vllm/ci/queue_timeseries.jsonl",
                        )
                        continue
                    if count_name == "waiting":
                        total_waiting += count
                    else:
                        total_running += count
            for total_name in ("total_waiting", "total_running"):
                total_value = row.get(total_name)
                if (
                    not isinstance(total_value, int)
                    or isinstance(total_value, bool)
                    or total_value < 0
                ):
                    self.error(
                        "queue-total-shape",
                        f"queue_timeseries row {idx} {total_name} must be a non-negative integer",
                        "data/vllm/ci/queue_timeseries.jsonl",
                    )
            if row.get("total_waiting") != total_waiting:
                self.error(
                    "queue-total-waiting",
                    f"queue_timeseries row {idx} total_waiting={row.get('total_waiting')} but queues sum to {total_waiting}",
                    "data/vllm/ci/queue_timeseries.jsonl",
                )
            if row.get("total_running") != total_running:
                self.error(
                    "queue-total-running",
                    f"queue_timeseries row {idx} total_running={row.get('total_running')} but queues sum to {total_running}",
                    "data/vllm/ci/queue_timeseries.jsonl",
                )
            for queue, queue_row in queues.items():
                if not isinstance(queue_row, dict):
                    continue
                for key in ("waiting_by_workload", "running_by_workload"):
                    split = queue_row.get(key)
                    if not isinstance(split, dict):
                        continue
                    base_key = key.replace("_by_workload", "")
                    split_total = sum((v or 0) for v in split.values())
                    if split_total > (queue_row.get(base_key) or 0):
                        workload_mismatches.append(
                            f"row {idx} {queue}.{key}={split_total} above {base_key}={queue_row.get(base_key)}"
                        )
        if workload_mismatches:
            examples = "; ".join(workload_mismatches[:3])
            self.warning(
                "queue-workload-split-drift",
                f"{len(workload_mismatches)} queue workload split rows exceed their metric snapshot; likely API timing drift. Examples: {examples}",
                "data/vllm/ci/queue_timeseries.jsonl",
            )
        if retired_queue_rows:
            self.error(
                "queue-retired-mi355b",
                f"Queue history contains {retired_queue_rows} retired amd_mi355B queue rows",
                "data/vllm/ci/queue_timeseries.jsonl",
            )
        cutoff = (
            latest_ts.timestamp() - 72 * 3600
            if latest_ts and latest_ts.tzinfo is not None
            else None
        )
        recent_rows = [
            row
            for row in rows
            if cutoff is None
            or ((parse_iso(row.get("ts")) or datetime.fromtimestamp(0, timezone.utc)).timestamp() >= cutoff)
        ]
        amd_workload = 0
        for row in recent_rows:
            for queue, queue_row in (row.get("queues") or {}).items():
                if is_amd_queue(queue) and not is_retired_queue(queue):
                    amd_workload += (queue_row.get("waiting") or 0) + (queue_row.get("running") or 0)
        # Zero is a legitimate observation (for example during a quiet fleet
        # window). Availability and source coverage are explicit in each row;
        # traffic volume must never be used as a proxy for collector success.

        jobs = self.load_json("data/vllm/ci/queue_jobs.json", {})
        jobs_ts = parse_iso(jobs.get("ts")) if isinstance(jobs, dict) else None
        if (
            jobs_ts is None
            or jobs_ts.tzinfo is None
            or jobs_ts.utcoffset() != timedelta(0)
            or not isinstance(jobs.get("ts"), str)
            or not jobs["ts"].endswith("Z")
        ):
            self.error(
                "queue-jobs-timestamp",
                "queue_jobs.json must contain a valid snapshot timestamp",
                "data/vllm/ci/queue_jobs.json",
            )
        details_status = jobs.get("details_status") if isinstance(jobs, dict) else None
        allowed_details_statuses = {
            "current",
            "retained_not_refreshed",
            "retained_due_to_page_cap",
            "retained_due_to_error",
        }
        legacy_detail_contract = (
            details_status is None
            and "details_status" not in latest
            and jobs.get("ts") == latest.get("ts")
        )
        if details_status not in allowed_details_statuses and not legacy_detail_contract:
            self.error(
                "queue-jobs-detail-status",
                "queue_jobs.json must identify whether its complete detail overlay is current or retained",
                "data/vllm/ci/queue_jobs.json",
            )
        if (
            not legacy_detail_contract
            and isinstance(jobs, dict)
            and jobs.get("details_observed_at") != jobs.get("ts")
        ):
            self.error(
                "queue-jobs-detail-timestamp",
                "queue_jobs.json details_observed_at must equal its compatibility ts",
                "data/vllm/ci/queue_jobs.json",
            )
        if not legacy_detail_contract and latest.get("metrics_observed_at") != latest.get("ts"):
            self.error(
                "queue-metrics-timestamp",
                "latest queue metrics_observed_at must equal the aggregate snapshot ts",
                "data/vllm/ci/queue_timeseries.jsonl",
            )
        if (
            not legacy_detail_contract
            and latest.get("details_observed_at") != jobs.get("details_observed_at")
        ):
            self.error(
                "queue-detail-generation-mismatch",
                "queue aggregate and queue_jobs.json must name the same complete detail generation",
                "data/vllm/ci/queue_jobs.json",
            )
        if not legacy_detail_contract and latest.get("details_status") != details_status:
            self.error(
                "queue-detail-status-mismatch",
                "queue aggregate and queue_jobs.json must name the same detail refresh status",
                "data/vllm/ci/queue_jobs.json",
            )
        if (
            not legacy_detail_contract
            and jobs.get("metrics_observed_at") != latest.get("metrics_observed_at")
        ):
            self.error(
                "queue-jobs-metrics-timestamp",
                "queue_jobs.json must name the metrics generation it was published beside",
                "data/vllm/ci/queue_jobs.json",
            )
        if (
            not legacy_detail_contract
            and jobs.get("details_refresh_attempted_at")
            != latest.get("details_refresh_attempted_at")
        ):
            self.error(
                "queue-detail-attempt-mismatch",
                "queue aggregate and queue_jobs.json must name the same detail attempt",
                "data/vllm/ci/queue_jobs.json",
            )
        if details_status == "retained_not_refreshed":
            if jobs.get("details_refresh_attempted_at") is not None:
                self.error(
                    "queue-detail-unattempted-status",
                    "retained_not_refreshed must not claim a detail refresh attempt",
                    "data/vllm/ci/queue_jobs.json",
                )
        elif details_status in allowed_details_statuses:
            if jobs.get("details_refresh_attempted_at") != latest.get("ts"):
                self.error(
                    "queue-detail-attempt-timestamp",
                    "a detail refresh attempt must use the current metrics generation timestamp",
                    "data/vllm/ci/queue_jobs.json",
                )
        if details_status == "current" and jobs.get("ts") != latest.get("ts"):
            self.error(
                "queue-current-detail-generation",
                "a current queue detail overlay must share the aggregate metrics timestamp",
                "data/vllm/ci/queue_jobs.json",
            )
        if (
            details_status in allowed_details_statuses - {"current"}
            and jobs_ts is not None
            and latest_ts is not None
            and jobs_ts > latest_ts
        ):
            self.error(
                "queue-retained-detail-future",
                "a retained queue detail overlay cannot be newer than current metrics",
                "data/vllm/ci/queue_jobs.json",
            )
        if not legacy_detail_contract:
            telemetry = latest.get("request_telemetry")
            if not isinstance(telemetry, dict):
                self.error(
                    "queue-request-telemetry",
                    "latest queue snapshot must publish bounded request-start telemetry",
                    "data/vllm/ci/queue_timeseries.jsonl",
                )
            else:
                metrics_starts = telemetry.get("metrics_request_starts")
                detail_starts = telemetry.get("details_request_starts")
                total_starts = telemetry.get("total_request_starts")
                if (
                    not isinstance(metrics_starts, int)
                    or isinstance(metrics_starts, bool)
                    or not 0 <= metrics_starts <= 2
                ):
                    self.error(
                        "queue-metrics-request-cap",
                        "queue metrics request starts must be an integer between zero and two",
                        "data/vllm/ci/queue_timeseries.jsonl",
                    )
                if (
                    not isinstance(detail_starts, int)
                    or isinstance(detail_starts, bool)
                    or not 0 <= detail_starts <= 12
                ):
                    self.error(
                        "queue-detail-request-cap",
                        "queue detail request starts must be an integer between zero and twelve",
                        "data/vllm/ci/queue_timeseries.jsonl",
                    )
                if (
                    isinstance(metrics_starts, int)
                    and not isinstance(metrics_starts, bool)
                    and isinstance(detail_starts, int)
                    and not isinstance(detail_starts, bool)
                    and total_starts != metrics_starts + detail_starts
                ):
                    self.error(
                        "queue-total-request-cap",
                        "queue total request starts must equal metrics plus detail starts",
                        "data/vllm/ci/queue_timeseries.jsonl",
                    )
                expected_detail_limit = (
                    0 if details_status == "retained_not_refreshed" else 12
                )
                if telemetry.get("metrics_request_limit") != 2:
                    self.error(
                        "queue-metrics-request-limit",
                        "queue metrics request telemetry must name the two-start allowance",
                        "data/vllm/ci/queue_timeseries.jsonl",
                    )
                if telemetry.get("details_request_limit") != expected_detail_limit:
                    self.error(
                        "queue-detail-request-limit",
                        "queue detail request telemetry disagrees with the refresh mode",
                        "data/vllm/ci/queue_timeseries.jsonl",
                    )
        pending = jobs.get("pending") if isinstance(jobs, dict) else []
        running = jobs.get("running") if isinstance(jobs, dict) else []
        if not isinstance(pending, list) or not isinstance(running, list):
            self.error("queue-jobs-shape", "queue_jobs.json pending/running must be lists")
        else:
            if require_current_scope:
                from vllm.build_operations_snapshot import (
                    EXECUTION_SCOPE_CONTRACT, QUEUE_JOB_PIPELINES, _valid_queue_ci_execution_proof,
                )
                from vllm.constants import amd_gpu_hardware
                from vllm.pipelines import is_cpu_only_job

                if (
                    jobs.get("hardware_scope") != "amd_mi_gpu"
                    or jobs.get("execution_scope_contract") != EXECUTION_SCOPE_CONTRACT
                ):
                    self.error(
                        "queue-runtime-execution-scope",
                        "Current queue details require the exact CI source CPU-exclusion contract",
                        "data/vllm/ci/queue_jobs.json",
                    )
                invalid_scope = sum(
                    not isinstance(job, dict)
                    or not isinstance(job.get("pipeline"), str) or job["pipeline"] not in QUEUE_JOB_PIPELINES
                    or not amd_gpu_hardware(job.get("queue") or job.get("q"))
                    or is_cpu_only_job(job)
                    or (job.get("pipeline") == "ci" and not _valid_queue_ci_execution_proof(job))
                    or ("workload" in job and job["workload"] != ("vllm" if job["pipeline"] == "ci" else "omni"))
                    for job in pending + running
                )
                if invalid_scope:
                    self.error(
                        "queue-job-execution-scope",
                        f"{invalid_scope} queue detail rows lack valid MI execution evidence",
                        "data/vllm/ci/queue_jobs.json",
                    )
            for kind, job_rows in (("pending", pending), ("running", running)):
                for job in job_rows[:100]:
                    if not isinstance(job, dict):
                        self.error("queue-job-row", f"{kind} job row must be an object", "data/vllm/ci/queue_jobs.json")
                        continue
                    missing = {"name", "queue", "url"} - set(job.keys())
                    if kind == "pending":
                        missing -= {"url"} if job.get("analysis_excluded") else set()
                        missing |= {"wait_min"} - set(job.keys())
                    if missing:
                        self.error(
                            "queue-job-row",
                            f"{kind} job row missing {sorted(missing)}",
                            "data/vllm/ci/queue_jobs.json",
                        )

        self.report.metrics["queue"] = {
            "snapshots": len(rows),
            "latest_ts": latest.get("ts"),
            "latest_total_waiting": latest.get("total_waiting"),
            "latest_total_running": latest.get("total_running"),
            "amd_workload_72h": amd_workload,
            "pending_jobs": len(pending) if isinstance(pending, list) else None,
            "running_jobs": len(running) if isinstance(running, list) else None,
        }
        if validate_derived:
            self.audit_queue_derived_projections()

    def audit_queue_derived_projections(self) -> None:
        """Recompute the two queue-owned browser projections and compare exactly."""
        history_relpath = "data/vllm/ci/queue_timeseries.jsonl"
        section_relpath = "data/vllm/ci/operations_v2/queue.json"
        chart_relpath = "data/vllm/ci/queue_history_chart.json"
        data_dir = self.root / "data/vllm/ci"
        try:
            from vllm.build_operations_snapshot import (
                _bounded_queue_history_chart,
                _filter_queue_snapshot,
                load_queue_history,
            )
            from vllm.build_queue_section import (
                build_queue_section,
                validate_queue_section_file,
            )

            history = load_queue_history(data_dir / "queue_timeseries.jsonl")
            expected_section = build_queue_section(data_dir)
            expected_chart, _encoded_chart = _bounded_queue_history_chart(
                [_filter_queue_snapshot(row) for row in history],
                history[-1].get("ts") if history else None,
            )
        except Exception as exc:
            self.error(
                "queue-derived-rebuild",
                f"Queue browser projections could not be recomputed: {exc}",
                history_relpath,
            )
            return

        try:
            validate_queue_section_file(self.root / section_relpath)
        except Exception as exc:
            self.error(
                "operations-queue-payload-budget",
                f"Queue section failed its exact producer contract: {exc}",
                section_relpath,
            )

        section = self.load_json(section_relpath, {})
        if section != expected_section:
            self.error(
                "queue-section-projection",
                "operations_v2/queue.json does not exactly match the validated queue inputs",
                section_relpath,
            )
        chart = self.load_json(chart_relpath, {})
        if chart != expected_chart:
            self.error(
                "queue-history-chart-projection",
                "queue_history_chart.json does not exactly match the validated queue history",
                chart_relpath,
            )

    def audit_queue_lifecycle(
        self,
        source_path: Path | None = None,
        *,
        require_current_scope: bool = False,
    ) -> None:
        path_obj = source_path or (self.root / "data/vllm/ci/queue_lifecycle.json")
        path = self.rel(path_obj)
        if not path_obj.is_file() or path_obj.is_symlink():
            self.error(
                "queue-lifecycle-missing",
                "queue_lifecycle.json must be a regular file",
                path,
            )
            return
        try:
            payload = json.loads(
                path_obj.read_text(),
                parse_constant=_reject_nonfinite_json_constant,
            )
        except (OSError, ValueError) as exc:
            self.error(
                "queue-lifecycle-json",
                f"queue lifecycle data is unreadable: {exc}",
                path,
            )
            return
        if not isinstance(payload, dict) or not payload:
            self.error(
                "queue-lifecycle-shape",
                "queue_lifecycle.json must contain a non-empty object",
                path,
            )
            return

        scope = _mapping(payload.get("scope"))
        expected_queues = scope.get("queues")
        if (
            not isinstance(expected_queues, list)
            or not expected_queues
            or len(set(map(str, expected_queues))) != len(expected_queues)
            or any(
                not isinstance(queue, str) or amd_gpu_hardware(queue) not in TARGET_HARDWARE
                for queue in expected_queues
            )
        ):
            self.error(
                "queue-lifecycle-scope",
                "queue lifecycle scope must list distinct MI250/MI300/MI355 queues",
                path,
            )
            expected_queues = []
        if scope.get("families") != list(TARGET_HARDWARE):
            self.error(
                "queue-lifecycle-families",
                f"queue lifecycle families are {scope.get('families')!r}",
                path,
            )

        window = _mapping(payload.get("window"))
        window_start = _parse_timestamp(window.get("start"))
        window_end = _parse_timestamp(window.get("end_exclusive"))
        if window.get("hours") != 2 or not window_start or not window_end:
            self.error(
                "queue-lifecycle-window",
                "queue lifecycle must publish a parseable exact two-hour half-open window",
                path,
            )
        elif abs((window_end - window_start).total_seconds() - 7200) > 1:
            self.error(
                "queue-lifecycle-window-duration",
                f"queue lifecycle window spans {(window_end - window_start).total_seconds()} seconds",
                path,
            )

        generated_at = _parse_timestamp(payload.get("generated_at"))
        if not generated_at:
            self.error("queue-lifecycle-generated-at", "invalid generated_at", path)
        else:
            age_hours = (datetime.now(timezone.utc) - generated_at).total_seconds() / 3600
            if age_hours > QUEUE_LIFECYCLE_MAX_AGE_HOURS:
                self.warning(
                    "queue-lifecycle-stale",
                    f"queue lifecycle aggregate is {age_hours:.1f}h old",
                    path,
                )

        coverage = _mapping(payload.get("coverage"))
        if not isinstance(coverage.get("complete"), bool):
            self.error(
                "queue-lifecycle-coverage-shape",
                "queue lifecycle coverage.complete must be boolean",
                path,
            )
        elif coverage.get("complete") is False:
            self.warning(
                "queue-lifecycle-incomplete",
                str(coverage.get("reason") or coverage.get("status") or "collection incomplete"),
                path,
            )

        def nonnegative_int(value: object) -> bool:
            return isinstance(value, int) and not isinstance(value, bool) and value >= 0

        timestamp_fields = coverage.get("timestamp_fields")
        retained_events: dict[str, int] = {}
        retained_durations: dict[str, int] = {}
        legacy_timestamp_keys = {
            "jobs",
            "with_runnable_at",
            "with_started_at",
            "with_finished_at",
            "events_in_retention",
        }
        legacy_timestamp_contract = (
            payload.get("schema_version") == 1
            and isinstance(timestamp_fields, dict)
            and set(timestamp_fields) == legacy_timestamp_keys
        )
        if legacy_timestamp_contract:
            self.warning(
                "queue-lifecycle-legacy-timestamp-coverage",
                (
                    "schema v1 timestamp coverage describes only the current API query; "
                    "retained-ledger duration coverage will be added by the next collection"
                ),
                path,
            )
            if require_current_scope:
                self.error(
                    "queue-lifecycle-current-scope-required",
                    "producer validation requires explicit retained-ledger timestamp coverage",
                    path,
                )
        if not isinstance(timestamp_fields, dict):
            self.error(
                "queue-lifecycle-timestamp-coverage",
                "coverage.timestamp_fields must describe the retained job ledger",
                path,
            )
        else:
            expected_retained_keys = {
                "scope",
                "jobs",
                "with_runnable_at",
                "with_started_at",
                "with_finished_at",
                "events_in_retention",
                "duration_samples_in_retention",
            }
            if (
                set(timestamp_fields) != expected_retained_keys
                and not legacy_timestamp_contract
            ):
                self.error(
                    "queue-lifecycle-timestamp-coverage",
                    "retained timestamp coverage has an invalid schema",
                    path,
                )
            if (
                not legacy_timestamp_contract
                and timestamp_fields.get("scope") != "retained_job_ledger"
            ):
                self.error(
                    "queue-lifecycle-timestamp-scope",
                    "coverage.timestamp_fields.scope must be retained_job_ledger",
                    path,
                )
            retained_jobs = timestamp_fields.get("jobs")
            observation_count = coverage.get("job_observation_count")
            if (
                not nonnegative_int(retained_jobs)
                or not nonnegative_int(observation_count)
                or (
                    not legacy_timestamp_contract
                    and retained_jobs != observation_count
                )
            ):
                self.error(
                    "queue-lifecycle-timestamp-jobs",
                    (
                        "retained timestamp coverage jobs must equal "
                        "coverage.job_observation_count"
                    ),
                    path,
                )
            for field in ("with_runnable_at", "with_started_at", "with_finished_at"):
                value = timestamp_fields.get(field)
                if not nonnegative_int(value) or (
                    nonnegative_int(retained_jobs) and value > retained_jobs
                ):
                    self.error(
                        "queue-lifecycle-timestamp-presence",
                        f"coverage.timestamp_fields.{field} is outside the retained scope",
                        path,
                    )

            events = timestamp_fields.get("events_in_retention")
            if not isinstance(events, dict) or set(events) != {
                "incoming",
                "served",
                "completed",
            } or any(not nonnegative_int(value) for value in events.values()):
                self.error(
                    "queue-lifecycle-timestamp-events",
                    "retained timestamp event counts are malformed",
                    path,
                )
            else:
                retained_events = events
                if coverage.get("event_count") != sum(events.values()):
                    self.error(
                        "queue-lifecycle-timestamp-event-total",
                        "retained timestamp event counts do not equal coverage.event_count",
                        path,
                    )
                if nonnegative_int(retained_jobs) and any(
                    value > retained_jobs for value in events.values()
                ):
                    self.error(
                        "queue-lifecycle-timestamp-event-scope",
                        "retained timestamp event counts exceed retained jobs",
                        path,
                    )

            if not legacy_timestamp_contract:
                durations = timestamp_fields.get("duration_samples_in_retention")
                if not isinstance(durations, dict) or set(durations) != {
                    "queue_wait",
                    "runtime",
                } or any(not nonnegative_int(value) for value in durations.values()):
                    self.error(
                        "queue-lifecycle-duration-samples",
                        "retained duration sample counts are malformed",
                        path,
                    )
                else:
                    retained_durations = durations
                    if retained_events and (
                        durations["queue_wait"] > retained_events["served"]
                        or durations["runtime"] > retained_events["completed"]
                    ):
                        self.error(
                            "queue-lifecycle-duration-scope",
                            "retained duration samples exceed their lifecycle event cohorts",
                            path,
                        )

        count_fields = (
            "incoming",
            "served",
            "completed",
            "passed",
            "failed",
            "soft_failed",
            "canceled",
            "timed_out",
            "expired",
            "broken",
            "skipped",
            "other_outcomes",
            "retry_attempts_completed",
            "retried_jobs_completed",
        )
        distribution_fields = ("queue_wait_seconds", "runtime_seconds")

        def audit_metric_block(label: str, block: Any) -> dict[str, int] | None:
            if not isinstance(block, dict):
                self.error("queue-lifecycle-metric-block", f"{label} is not an object", path)
                return None
            counts: dict[str, int] = {}
            for field in count_fields:
                value = block.get(field)
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    self.error(
                        "queue-lifecycle-count",
                        f"{label}.{field} must be a non-negative integer, got {value!r}",
                        path,
                    )
                    return None
                counts[field] = value
            outcomes = sum(
                counts[field]
                for field in (
                    "passed",
                    "failed",
                    "soft_failed",
                    "canceled",
                    "timed_out",
                    "expired",
                    "broken",
                    "skipped",
                    "other_outcomes",
                )
            )
            if outcomes != counts["completed"]:
                self.error(
                    "queue-lifecycle-outcomes",
                    f"{label} completion outcomes sum to {outcomes}, completed={counts['completed']}",
                    path,
                )
            if counts["retried_jobs_completed"] > counts["completed"]:
                self.error(
                    "queue-lifecycle-retried-jobs",
                    f"{label}.retried_jobs_completed exceeds completed jobs",
                    path,
                )
            for field in distribution_fields:
                distribution = block.get(field)
                if not isinstance(distribution, dict):
                    self.error(
                        "queue-lifecycle-distribution",
                        f"{label}.{field} is not an object",
                        path,
                    )
                    continue
                sample_count = distribution.get("count")
                if not isinstance(sample_count, int) or isinstance(sample_count, bool) or sample_count < 0:
                    self.error(
                        "queue-lifecycle-distribution-count",
                        f"{label}.{field}.count must be a non-negative integer",
                        path,
                    )
                for statistic in ("min", "p50", "p95", "max", "avg"):
                    value = distribution.get(statistic)
                    if value is not None and (
                        isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0
                    ):
                        self.error(
                            "queue-lifecycle-distribution-value",
                            f"{label}.{field}.{statistic} must be null or non-negative",
                            path,
                        )
            return counts

        totals = audit_metric_block("totals", payload.get("totals"))
        queues = payload.get("queues")
        if not isinstance(queues, dict) or set(queues) != set(expected_queues):
            self.error(
                "queue-lifecycle-queue-map",
                "queue lifecycle queue map must contain exactly the scoped queues",
                path,
            )
            queues = queues if isinstance(queues, dict) else {}
        queue_counts = {
            queue: audit_metric_block(f"queues.{queue}", queues.get(queue))
            for queue in expected_queues
        }
        if totals is not None and all(value is not None for value in queue_counts.values()):
            for field in count_fields:
                queue_sum = sum((value or {})[field] for value in queue_counts.values())
                if queue_sum != totals[field]:
                    self.error(
                        "queue-lifecycle-total",
                        f"totals.{field}={totals[field]} but queue rows sum to {queue_sum}",
                        path,
                    )

        hourly = payload.get("hourly")
        if not isinstance(hourly, list) or not hourly:
            self.error("queue-lifecycle-hourly", "queue lifecycle hourly rows are missing", path)
        else:
            for index, bucket in enumerate(hourly):
                if not isinstance(bucket, dict):
                    self.error(
                        "queue-lifecycle-hourly-row",
                        f"hourly[{index}] is not an object",
                        path,
                    )
                    continue
                start = _parse_timestamp(bucket.get("start"))
                end = _parse_timestamp(bucket.get("end_exclusive"))
                if not start or not end or start >= end:
                    self.error(
                        "queue-lifecycle-hourly-window",
                        f"hourly[{index}] has invalid half-open timestamps",
                        path,
                    )
                audit_metric_block(f"hourly[{index}].totals", bucket.get("totals"))

        retention = _mapping(payload.get("retention"))
        if retention.get("days") != 7:
            self.error(
                "queue-lifecycle-retention",
                f"queue lifecycle retention days must be 7, got {retention.get('days')!r}",
                path,
            )
        retention_start = _parse_timestamp(retention.get("event_start"))
        retention_end = _parse_timestamp(retention.get("end_exclusive"))
        if not retention_start or not retention_end or retention_start >= retention_end:
            self.error(
                "queue-lifecycle-retention-window",
                "queue lifecycle retention must have valid increasing half-open timestamps",
                path,
            )

        daily_wait_times = payload.get("daily_wait_times")
        if not isinstance(daily_wait_times, dict):
            self.error(
                "queue-lifecycle-daily-waits-shape",
                "daily_wait_times must be an object",
                path,
            )
        else:
                expected_metadata = {
                    "unit": "seconds",
                    "day_timezone": "UTC",
                    "attributed_by": "timestamps.started_at",
                }
                for field, expected in expected_metadata.items():
                    if daily_wait_times.get(field) != expected:
                        self.error(
                            "queue-lifecycle-daily-waits-metadata",
                            f"daily_wait_times.{field} must be {expected!r}",
                            path,
                        )
                day_rows = daily_wait_times.get("days")
                if not isinstance(day_rows, list) or not day_rows:
                    self.error(
                        "queue-lifecycle-daily-waits-days",
                        "daily_wait_times.days must be a non-empty list",
                        path,
                    )
                elif retention_start and retention_end and retention_start < retention_end:
                    cursor = retention_start.replace(hour=0, minute=0, second=0, microsecond=0)
                    expected_dates = []
                    while cursor < retention_end:
                        expected_dates.append(cursor.date().isoformat())
                        cursor += timedelta(days=1)
                    actual_dates = [
                        row.get("date") if isinstance(row, dict) else None for row in day_rows
                    ]
                    if actual_dates != expected_dates:
                        self.error(
                            "queue-lifecycle-daily-waits-dates",
                            "daily_wait_times.days must contain every intersecting UTC date in order",
                            path,
                        )

                    cursor = retention_start.replace(hour=0, minute=0, second=0, microsecond=0)
                    total_wait_samples = 0
                    published_wait_samples = 0
                    compacted_dates: list[str] = []
                    for index, row in enumerate(day_rows):
                        if not isinstance(row, dict):
                            self.error(
                                "queue-lifecycle-daily-waits-row",
                                f"daily_wait_times.days[{index}] is not an object",
                                path,
                            )
                            cursor += timedelta(days=1)
                            continue
                        base_keys = {
                            "date",
                            "start",
                            "end_exclusive",
                            "partial",
                            "sample_count",
                            "served_job_wait_seconds",
                        }
                        compacted = row.get("vector_complete") is False
                        expected_keys = (
                            base_keys
                            | {
                                "vector_complete",
                                "published_sample_count",
                                "omitted_sample_count",
                                "distribution",
                            }
                            if compacted
                            else base_keys
                        )
                        if set(row) != expected_keys:
                            self.error(
                                "queue-lifecycle-daily-waits-row",
                                f"daily_wait_times.days[{index}] has an invalid schema",
                                path,
                            )
                        calendar_end = cursor + timedelta(days=1)
                        expected_start = max(cursor, retention_start)
                        expected_end = min(calendar_end, retention_end)
                        row_start = _parse_timestamp(row.get("start"))
                        row_end = _parse_timestamp(row.get("end_exclusive"))
                        if row_start != expected_start or row_end != expected_end:
                            self.error(
                                "queue-lifecycle-daily-waits-window",
                                f"daily_wait_times.days[{index}] has incorrect observed bounds",
                                path,
                            )
                        expected_partial = (
                            expected_start != cursor or expected_end != calendar_end
                        )
                        if row.get("partial") is not expected_partial:
                            self.error(
                                "queue-lifecycle-daily-waits-partial",
                                f"daily_wait_times.days[{index}].partial is incorrect",
                                path,
                            )
                        waits = row.get("served_job_wait_seconds")
                        valid_waits = isinstance(waits, list) and all(
                            isinstance(value, (int, float))
                            and not isinstance(value, bool)
                            and math.isfinite(value)
                            and value >= 0
                            for value in (waits or [])
                        )
                        if not valid_waits:
                            self.error(
                                "queue-lifecycle-daily-waits-vector",
                                f"daily_wait_times.days[{index}] has invalid wait values",
                                path,
                            )
                        elif waits != sorted(waits):
                            self.error(
                                "queue-lifecycle-daily-waits-order",
                                f"daily_wait_times.days[{index}] wait vector is not sorted",
                                path,
                            )
                        sample_count = row.get("sample_count")
                        if not nonnegative_int(sample_count) or not isinstance(waits, list):
                            self.error(
                                "queue-lifecycle-daily-waits-count",
                                f"daily_wait_times.days[{index}].sample_count is invalid",
                                path,
                            )
                        elif compacted:
                            published_count = row.get("published_sample_count")
                            omitted_count = row.get("omitted_sample_count")
                            distribution = row.get("distribution")
                            distribution_values = [
                                _mapping(distribution).get(field)
                                for field in ("min", "p50", "p95", "avg", "max")
                            ]
                            distribution_valid = bool(
                                isinstance(distribution, dict)
                                and set(distribution)
                                == {"count", "min", "p50", "p95", "max", "avg"}
                                and distribution.get("count") == sample_count
                                and sample_count > 0
                                and all(
                                    isinstance(value, (int, float))
                                    and not isinstance(value, bool)
                                    and math.isfinite(value)
                                    and value >= 0
                                    for value in distribution_values
                                )
                                and distribution["min"]
                                <= distribution["p50"]
                                <= distribution["p95"]
                                <= distribution["max"]
                                and distribution["min"]
                                <= distribution["avg"]
                                <= distribution["max"]
                            )
                            if (
                                not nonnegative_int(published_count)
                                or published_count != len(waits)
                                or not nonnegative_int(omitted_count)
                                or published_count + omitted_count != sample_count
                                or omitted_count == 0
                                or not valid_waits
                                or not distribution_valid
                            ):
                                self.error(
                                    "queue-lifecycle-daily-waits-compaction",
                                    f"daily_wait_times.days[{index}] has invalid bounded-vector metadata",
                                    path,
                                )
                            total_wait_samples += sample_count
                            published_wait_samples += len(waits)
                            compacted_dates.append(str(row.get("date") or ""))
                        elif sample_count != len(waits):
                            self.error(
                                "queue-lifecycle-daily-waits-count",
                                f"daily_wait_times.days[{index}].sample_count does not match its vector",
                                path,
                            )
                        elif valid_waits:
                            total_wait_samples += sample_count
                            published_wait_samples += sample_count
                        cursor = calendar_end

                    vector_coverage = daily_wait_times.get("vector_coverage")
                    if compacted_dates:
                        expected_vector_coverage = {
                            "complete": False,
                            "observed_sample_count": total_wait_samples,
                            "published_sample_count": published_wait_samples,
                            "compacted_dates": compacted_dates,
                            "method": "oldest_whole_day_vectors_replaced_by_exact_distribution_summary",
                        }
                        if vector_coverage != expected_vector_coverage:
                            self.error(
                                "queue-lifecycle-daily-waits-vector-coverage",
                                "daily_wait_times.vector_coverage does not reconcile compacted days",
                                path,
                            )
                    elif vector_coverage is not None:
                        self.error(
                            "queue-lifecycle-daily-waits-vector-coverage",
                            "daily_wait_times.vector_coverage is present without compacted days",
                            path,
                        )

                    served_events = _mapping(
                        _mapping(coverage.get("timestamp_fields")).get("events_in_retention")
                    ).get("served")
                    if (
                        isinstance(served_events, int)
                        and not isinstance(served_events, bool)
                        and total_wait_samples > served_events
                    ):
                        self.error(
                            "queue-lifecycle-daily-waits-total",
                            "daily wait samples exceed observed served events",
                            path,
                        )
                    retained_wait_samples = retained_durations.get("queue_wait")
                    if (
                        nonnegative_int(retained_wait_samples)
                        and total_wait_samples != retained_wait_samples
                    ):
                        self.error(
                            "queue-lifecycle-daily-waits-coverage-reconciliation",
                            (
                                f"daily wait vectors contain {total_wait_samples} samples, "
                                "but retained-ledger timestamp coverage reports "
                                f"{retained_wait_samples}"
                            ),
                            path,
                        )
                    hourly_wait_samples = (
                        sum(
                            _safe_int(
                                _mapping(
                                    _mapping(_mapping(bucket).get("totals")).get(
                                        "queue_wait_seconds"
                                    )
                                ).get("count")
                            )
                            for bucket in hourly
                            if isinstance(bucket, dict)
                        )
                        if isinstance(hourly, list)
                        else 0
                    )
                    if total_wait_samples != hourly_wait_samples:
                        self.error(
                            "queue-lifecycle-daily-waits-hourly-reconciliation",
                            (
                                f"daily wait vectors contain {total_wait_samples} samples, "
                                f"but UTC hourly buckets contain {hourly_wait_samples}"
                            ),
                            path,
                        )
        provenance = payload.get("provenance")
        if not isinstance(provenance, dict):
            self.error("queue-lifecycle-provenance", "provenance must be an object", path)
        else:
            collection = provenance.get("collection")
            if not isinstance(collection, dict):
                self.error(
                    "queue-lifecycle-query-coverage",
                    "provenance.collection must describe the current API query",
                    path,
                )
            else:
                query_fields = collection.get("timestamp_coverage")
                expected_query_keys = {
                    "scope",
                    "jobs",
                    "with_runnable_at",
                    "with_started_at",
                    "with_finished_at",
                    "events_in_retention",
                    "duration_samples_in_retention",
                }
                if legacy_timestamp_contract:
                    legacy_jobs = (
                        query_fields.get("jobs")
                        if isinstance(query_fields, dict)
                        else None
                    )
                    if (
                        not isinstance(query_fields, dict)
                        or set(query_fields) != legacy_timestamp_keys
                        or query_fields != timestamp_fields
                        or not nonnegative_int(legacy_jobs)
                        or not nonnegative_int(collection.get("unique_jobs"))
                        or legacy_jobs != collection.get("unique_jobs")
                    ):
                        self.error(
                            "queue-lifecycle-query-coverage",
                            (
                                "legacy current-query timestamp coverage must reconcile "
                                "with coverage.timestamp_fields and collection.unique_jobs"
                            ),
                            path,
                        )
                elif (
                    not isinstance(query_fields, dict)
                    or set(query_fields) != expected_query_keys
                ):
                    self.error(
                        "queue-lifecycle-query-coverage",
                        "current-query timestamp coverage has an invalid schema",
                        path,
                    )
                else:
                    query_jobs = query_fields.get("jobs")
                    unique_jobs = collection.get("unique_jobs")
                    if (
                        query_fields.get("scope")
                        != "current_api_query_before_ledger_merge"
                        or not nonnegative_int(query_jobs)
                        or not nonnegative_int(unique_jobs)
                        or query_jobs != unique_jobs
                    ):
                        self.error(
                            "queue-lifecycle-query-scope",
                            (
                                "current-query timestamp coverage must use the query scope "
                                "and reconcile with collection.unique_jobs"
                            ),
                            path,
                        )
                    if nonnegative_int(query_jobs):
                        for field in (
                            "with_runnable_at",
                            "with_started_at",
                            "with_finished_at",
                        ):
                            value = query_fields.get(field)
                            if not nonnegative_int(value) or value > query_jobs:
                                self.error(
                                    "queue-lifecycle-query-presence",
                                    f"current-query {field} is outside the query scope",
                                    path,
                                )
                    query_events = query_fields.get("events_in_retention")
                    query_durations = query_fields.get("duration_samples_in_retention")
                    if (
                        not isinstance(query_events, dict)
                        or set(query_events) != {"incoming", "served", "completed"}
                        or any(not nonnegative_int(value) for value in query_events.values())
                        or (
                            nonnegative_int(query_jobs)
                            and any(value > query_jobs for value in query_events.values())
                        )
                    ):
                        self.error(
                            "queue-lifecycle-query-events",
                            "current-query event coverage is malformed or outside its scope",
                            path,
                        )
                    if (
                        not isinstance(query_durations, dict)
                        or set(query_durations) != {"queue_wait", "runtime"}
                        or any(not nonnegative_int(value) for value in query_durations.values())
                    ):
                        self.error(
                            "queue-lifecycle-query-durations",
                            "current-query duration coverage is malformed",
                            path,
                        )
                    elif isinstance(query_events, dict) and all(
                        nonnegative_int(query_events.get(field))
                        for field in ("served", "completed")
                    ) and (
                        query_durations["queue_wait"] > query_events["served"]
                        or query_durations["runtime"] > query_events["completed"]
                    ):
                        self.error(
                            "queue-lifecycle-query-duration-scope",
                            "current-query duration samples exceed their event cohorts",
                            path,
                        )

        self.report.metrics["queue_lifecycle"] = {
            "generated_at": payload.get("generated_at"),
            "coverage_complete": coverage.get("complete"),
            "window": window,
            "totals": payload.get("totals"),
        }

    def audit_dns_failures(self, source_path: Path | None = None) -> None:
        """Validate the bounded, privacy-minimized DNS observability dataset."""
        path_obj = source_path or (self.root / DNS_FAILURES_DATA_PATH)
        path = self.rel(path_obj)
        if not path_obj.is_file() or path_obj.is_symlink():
            self.error(
                "dns-health-missing",
                "dns_failures.json must be a regular file",
                path,
            )
            return
        try:
            raw = path_obj.read_text()
            payload = json.loads(
                raw,
                parse_constant=_reject_nonfinite_json_constant,
            )
        except (OSError, ValueError) as exc:
            self.error("dns-health-json", f"DNS health data is unreadable: {exc}", path)
            return

        size = len(raw.encode("utf-8"))
        if size > DNS_FAILURES_MAX_BYTES:
            self.error(
                "dns-health-payload-budget",
                f"dns_failures.json is {size} bytes; limit is {DNS_FAILURES_MAX_BYTES}",
                path,
            )
        # Fixed classifier enums such as ``getaddrinfo_eai_again`` are safe
        # public metadata even though they contain words found in raw error
        # text. Scan the complete payload only for credentials and URLs; raw
        # log prose is rejected below at every free-form display field.
        if DNS_SECRET_OR_URL_RE.search(raw):
            self.error(
                "dns-health-sensitive-content",
                "DNS health data contains a URL, secret marker, or raw-log text",
                path,
            )
        if not isinstance(payload, dict):
            self.error("dns-health-shape", "DNS health data must be an object", path)
            return

        def exact_keys(value: Any, expected: set[str], label: str) -> dict:
            if not isinstance(value, dict):
                self.error(
                    "dns-health-shape",
                    f"{label} must be an object",
                    path,
                )
                return {}
            if set(value) != expected:
                self.error(
                    "dns-health-schema",
                    f"{label} must contain exactly {sorted(expected)}, got {sorted(value)}",
                    path,
                )
            return value

        def utc_timestamp(value: Any, label: str) -> datetime | None:
            if not isinstance(value, str) or not value.endswith("Z"):
                self.error(
                    "dns-health-timestamp",
                    f"{label} must be a UTC timestamp ending in Z",
                    path,
                )
                return None
            parsed = _parse_timestamp(value)
            if parsed is None:
                self.error(
                    "dns-health-timestamp",
                    f"{label} is not a valid timestamp: {value!r}",
                    path,
                )
            elif DNS_UTC_SECOND_RE.fullmatch(value) is None:
                self.error(
                    "dns-health-timestamp",
                    f"{label} must use canonical whole-second UTC form",
                    path,
                )
            return parsed

        def safe_coordinate(value: Any, label: str) -> bool:
            valid = (
                isinstance(value, str)
                and DNS_SAFE_COORD_RE.fullmatch(value) is not None
                and DNS_SECRET_OR_URL_RE.search(value) is None
                and DNS_RAW_LOG_RE.search(value) is None
            )
            if not valid:
                self.error(
                    "dns-health-coordinate",
                    f"{label} is not a bounded safe display coordinate",
                    path,
                )
            return valid

        def safe_hardware(value: Any, label: str) -> bool:
            valid = isinstance(value, str) and re.fullmatch(r"MI[0-9]{3,4}", value) is not None
            if not valid:
                self.error(
                    "dns-health-hardware",
                    f"{label} must be a canonical MI hardware family",
                    path,
                )
            return valid

        def queue_matches_hardware(queue: Any, hardware: Any, label: str) -> bool:
            match = re.match(r"^amd_mi([0-9]{3,4})(?:_|$)", str(queue or ""), re.IGNORECASE)
            valid = bool(match and hardware == f"MI{match.group(1)}")
            if not valid:
                self.error(
                    "dns-health-queue-hardware",
                    f"{label} queue and hardware family disagree",
                    path,
                )
            return valid

        has_publication_retention = "publication_retention" in payload
        has_outcome_contract = "outcome_contract" in payload
        top_keys = set(DNS_PUBLIC_OUTPUT_TOP_LEVEL_KEYS)
        if not has_publication_retention:
            top_keys.remove("publication_retention")
        if not has_outcome_contract:
            top_keys.remove("outcome_contract")
        exact_keys(payload, top_keys, "dns_failures.json")

        publication_window_rows: dict[str, dict[str, Any]] = {}
        publication_evidence: dict[str, Any] = {}
        if has_publication_retention:
            publication = exact_keys(
                payload.get("publication_retention"),
                set(DNS_PUBLICATION_RETENTION_KEYS),
                "publication_retention",
            )
            if publication.get("policy") != DNS_PUBLICATION_RETENTION_POLICY:
                self.error(
                    "dns-health-publication-retention",
                    "DNS publication retention policy is unsupported",
                    path,
                )
            publication_max_bytes = publication.get("max_bytes")
            if (
                not _is_nonnegative_int(publication_max_bytes)
                or publication_max_bytes <= 0
                or (
                    publication_max_bytes > DNS_FAILURES_MAX_BYTES
                    and publication_max_bytes != DNS_FAILURES_LEGACY_MAX_BYTES
                )
            ):
                self.error(
                    "dns-health-publication-retention",
                    (
                        "DNS publication retention max_bytes must fit the current "
                        "public DNS budget or its explicit 8 MiB migration contract"
                    ),
                    path,
                )
            elif size > publication_max_bytes:
                self.error(
                    "dns-health-publication-retention",
                    "DNS payload exceeds its declared publication retention bound",
                    path,
                )
            if publication.get("aggregate_scalars_complete") is not True:
                self.error(
                    "dns-health-publication-retention",
                    "DNS compacted detail must preserve every aggregate scalar",
                    path,
                )

            def publication_counts(value: Any, label: str) -> dict[str, Any]:
                counts = exact_keys(
                    value,
                    set(DNS_PUBLICATION_RETENTION_COUNT_KEYS),
                    label,
                )
                source = counts.get("source")
                published = counts.get("published")
                omitted = counts.get("omitted")
                complete = counts.get("complete")
                if (
                    not _is_nonnegative_int(source)
                    or not _is_nonnegative_int(published)
                    or not _is_nonnegative_int(omitted)
                    or source != published + omitted
                    or not isinstance(complete, bool)
                    or complete != (omitted == 0)
                ):
                    self.error(
                        "dns-health-publication-retention",
                        f"{label} counts do not reconcile",
                        path,
                    )
                    return {}
                return counts

            option_ids = {option_id for option_id, _, _ in DNS_WINDOW_OPTIONS}
            window_rows = exact_keys(
                publication.get("window_rows"),
                option_ids,
                "publication_retention.window_rows",
            )
            publication_window_rows = {
                option_id: publication_counts(
                    window_rows.get(option_id),
                    f"publication_retention.window_rows.{option_id}",
                )
                for option_id, _, _ in DNS_WINDOW_OPTIONS
            }
            publication_evidence = publication_counts(
                publication.get("evidence"),
                "publication_retention.evidence",
            )
            complete = publication.get("complete_relative_to_source")
            detail_counts = [
                *publication_window_rows.values(),
                publication_evidence,
            ]
            if not isinstance(complete, bool) or complete != all(
                counts.get("omitted") == 0 for counts in detail_counts if counts
            ) or any(not counts for counts in detail_counts):
                self.error(
                    "dns-health-publication-retention",
                    "DNS publication completeness disagrees with omitted detail rows",
                    path,
                )
        if payload.get("schema_version") != 1:
            self.error(
                "dns-health-schema-version",
                f"DNS health schema_version must be 1, got {payload.get('schema_version')!r}",
                path,
            )
        if has_outcome_contract:
            if payload.get("outcome_contract") != DNS_OUTCOME_CONTRACT:
                self.error(
                    "dns-health-outcome-contract",
                    f"DNS health outcome_contract must be {DNS_OUTCOME_CONTRACT!r}",
                    path,
                )
        else:
            self.warning(
                "dns-health-outcome-contract-legacy",
                "DNS health payload predates exact passed/soft-failed/hard-failed outcome rollups",
                path,
            )

        expected_options = [
            {"id": option_id, "label": label, "hours": hours}
            for option_id, label, hours in DNS_WINDOW_OPTIONS
        ]
        if payload.get("window_options") != expected_options:
            self.error(
                "dns-health-window-options",
                "DNS health window_options must be the canonical ordered seven presets",
                path,
            )
        if payload.get("default_window") != "24h":
            self.error(
                "dns-health-default-window",
                "DNS health default_window must be '24h'",
                path,
            )
        if payload.get("count_basis") != (
            "distinct_buildkite_job_attempts_with_strong_dns_evidence"
        ):
            self.error(
                "dns-health-count-basis",
                "DNS health count_basis changed from the distinct-job-attempt contract",
                path,
            )

        scope = exact_keys(
            payload.get("scope"),
            {
                "organization",
                "pipelines",
                "branches",
                "job_types",
                "states",
                "queue_scope",
                "hardware_scope",
                "retried_jobs",
            },
            "scope",
        )
        expected_scope = {
            "organization": "vllm",
            "pipelines": list(DNS_PIPELINES),
            "branches": "all",
            "job_types": ["script"],
            "states": list(DNS_SCANNED_JOB_STATES),
            "queue_scope": "active_amd_gpu",
            "hardware_scope": "amd_mi_gpu",
            "retried_jobs": "included",
        }
        legacy_generated_at = _parse_timestamp(payload.get("generated_at"))
        legacy_scope_allowed = (
            legacy_generated_at is not None
            and legacy_generated_at < DNS_ALL_STATES_SCOPE_RETIRED_AT
            and scope == {**expected_scope, "states": ["passed", "soft", "hard"]}
        )
        if scope != expected_scope and not legacy_scope_allowed:
            self.error(
                "dns-health-scope",
                "DNS health scope must remain all branches, failed script attempts, and active AMD GPU queues",
                path,
            )

        classifier = exact_keys(
            payload.get("classifier"),
            {"id", "episode_gap_seconds", "max_log_bytes", "target_categories"},
            "classifier",
        )
        if classifier != {
            "id": "dns-v1",
            "episode_gap_seconds": 5,
            "max_log_bytes": 16 * 1024 * 1024,
            "target_categories": list(DNS_TARGET_CATEGORIES),
        }:
            self.error(
                "dns-health-classifier",
                "DNS health classifier metadata does not match the dns-v1 contract",
                path,
            )

        generated_at = utc_timestamp(payload.get("generated_at"), "generated_at")
        retention = exact_keys(
            payload.get("retention"),
            {"start", "end_exclusive", "hours"},
            "retention",
        )
        retention_start = utc_timestamp(retention.get("start"), "retention.start")
        retention_end = utc_timestamp(
            retention.get("end_exclusive"), "retention.end_exclusive"
        )
        if retention.get("hours") != 720:
            self.error(
                "dns-health-retention",
                f"DNS health retention.hours must be 720, got {retention.get('hours')!r}",
                path,
            )
        if (
            retention_start is not None
            and retention_end is not None
            and retention_end - retention_start != timedelta(hours=720)
        ):
            self.error(
                "dns-health-retention",
                "DNS health retention must be an exact half-open 720-hour interval",
                path,
            )
        if generated_at is not None and generated_at > datetime.now(timezone.utc) + timedelta(minutes=10):
            self.error(
                "dns-health-future",
                "DNS health generated_at is more than ten minutes in the future",
                path,
            )
        if generated_at is not None and retention_end is not None and generated_at != retention_end:
            self.error(
                "dns-health-retention",
                "generated_at must equal retention.end_exclusive",
                path,
            )

        coverage_count_fields = (
            "eligible_jobs",
            "scanned_jobs",
            "positive_jobs",
            "negative_jobs",
            "pending_jobs",
            "unavailable_jobs",
            "oversize_jobs",
        )

        def validate_coverage(value: Any, label: str, *, top_level: bool) -> dict:
            expected = {
                "status",
                "complete",
                "discovery_complete",
                *coverage_count_fields,
            }
            if top_level:
                expected |= {"discovery_start", "discovery_end_exclusive"}
            block = exact_keys(value, expected, label)
            status = block.get("status")
            complete = block.get("complete")
            discovery_complete = block.get("discovery_complete")
            if status not in DNS_COVERAGE_STATUSES:
                self.error(
                    "dns-health-coverage-status",
                    f"{label}.status has an unknown value: {status!r}",
                    path,
                )
            if not isinstance(complete, bool) or not isinstance(discovery_complete, bool):
                self.error(
                    "dns-health-coverage-flags",
                    f"{label} completeness fields must be booleans",
                    path,
                )
            if isinstance(complete, bool) and complete != (status == "complete"):
                self.error(
                    "dns-health-coverage-status",
                    f"{label}.complete disagrees with status={status!r}",
                    path,
                )
            counts: dict[str, int] = {}
            for count_field in coverage_count_fields:
                raw_count = block.get(count_field)
                if not _is_nonnegative_int(raw_count):
                    self.error(
                        "dns-health-coverage-count",
                        f"{label}.{count_field} must be a non-negative integer",
                        path,
                    )
                else:
                    counts[count_field] = raw_count
            if len(counts) == len(coverage_count_fields):
                classified = sum(
                    counts[count_field]
                    for count_field in (
                        "positive_jobs",
                        "negative_jobs",
                        "pending_jobs",
                        "unavailable_jobs",
                        "oversize_jobs",
                    )
                )
                if classified != counts["eligible_jobs"]:
                    self.error(
                        "dns-health-coverage-reconciliation",
                        f"{label} job-state counts sum to {classified}, eligible_jobs={counts['eligible_jobs']}",
                        path,
                    )
                if counts["scanned_jobs"] != counts["positive_jobs"] + counts["negative_jobs"]:
                    self.error(
                        "dns-health-coverage-reconciliation",
                        f"{label}.scanned_jobs must equal positive+negative jobs",
                        path,
                    )
                gaps = sum(
                    counts[count_field]
                    for count_field in ("pending_jobs", "unavailable_jobs", "oversize_jobs")
                )
                expected_complete = discovery_complete is True and gaps == 0
                if (
                    status in {"partial", "complete"}
                    and isinstance(complete, bool)
                    and complete != expected_complete
                ):
                    self.error(
                        "dns-health-false-complete",
                        f"{label} completeness disagrees with discovery and gap counts",
                        path,
                    )
                if status == "not_collected" and (
                    complete is not False
                    or discovery_complete is not False
                    or any(counts.values())
                ):
                    self.error(
                        "dns-health-seed",
                        f"{label} not_collected state must be incomplete with zero observations",
                        path,
                    )
            if top_level:
                discovery_start = utc_timestamp(
                    block.get("discovery_start"), f"{label}.discovery_start"
                )
                discovery_end = utc_timestamp(
                    block.get("discovery_end_exclusive"),
                    f"{label}.discovery_end_exclusive",
                )
                if (
                    discovery_start is not None
                    and discovery_end is not None
                    and discovery_start >= discovery_end
                ):
                    self.error(
                        "dns-health-discovery-window",
                        f"{label} discovery interval must be non-empty and half-open",
                        path,
                    )
                if (
                    discovery_end is not None
                    and retention_end is not None
                    and discovery_end != retention_end
                ):
                    self.error(
                        "dns-health-discovery-window",
                        f"{label}.discovery_end_exclusive must equal generated_at",
                        path,
                    )
                if (
                    discovery_start is not None
                    and retention_start is not None
                    and discovery_start < retention_start
                ):
                    self.error(
                        "dns-health-discovery-window",
                        f"{label}.discovery_start cannot precede retained data",
                        path,
                    )
                if (
                    complete is True
                    and retention_start is not None
                    and retention_end is not None
                    and discovery_start is not None
                    and discovery_end is not None
                    and (discovery_start > retention_start or discovery_end < retention_end)
                ):
                    self.error(
                        "dns-health-false-complete",
                        "complete DNS coverage does not span the retained interval",
                        path,
                    )
            return block

        coverage = validate_coverage(payload.get("coverage"), "coverage", top_level=True)
        coverage_status = coverage.get("status")
        coverage_discovery_start = (
            _parse_timestamp(coverage.get("discovery_start"))
            if isinstance(coverage.get("discovery_start"), str)
            else None
        )
        coverage_discovery_end = (
            _parse_timestamp(coverage.get("discovery_end_exclusive"))
            if isinstance(coverage.get("discovery_end_exclusive"), str)
            else None
        )
        if (
            coverage_status in {"partial", "complete"}
            and retention_start is not None
            and retention_end is not None
            and coverage_discovery_start is not None
            and coverage_discovery_end is not None
        ):
            expected_discovery_complete = (
                coverage_discovery_start <= retention_start
                and coverage_discovery_end >= retention_end
            )
            if coverage.get("discovery_complete") != expected_discovery_complete:
                self.error(
                    "dns-health-discovery-window",
                    "coverage.discovery_complete disagrees with the discovery interval",
                    path,
                )

        windows = exact_keys(
            payload.get("windows"),
            {option_id for option_id, _, _ in DNS_WINDOW_OPTIONS},
            "windows",
        )
        totals_keys = {
            "affected_jobs",
            "episodes",
            "huggingface_affected_jobs",
            "queues",
            "nodes",
            "evidence_total",
        }
        row_keys = {
            "queue",
            "node",
            "hardware",
            "affected_jobs",
            "episodes",
            "huggingface_affected_jobs",
            "evidence_total",
        }
        if has_outcome_contract:
            totals_keys.update(DNS_OUTCOME_COUNT_FIELDS)
            row_keys.update(DNS_OUTCOME_COUNT_FIELDS)
        window_blocks: dict[str, dict[str, Any]] = {}
        previous_totals: dict[str, int] | None = None
        for option_id, _, hours in DNS_WINDOW_OPTIONS:
            block = exact_keys(
                windows.get(option_id),
                {"start", "end_exclusive", "coverage", "totals", "rows"},
                f"windows.{option_id}",
            )
            start = utc_timestamp(block.get("start"), f"windows.{option_id}.start")
            end = utc_timestamp(
                block.get("end_exclusive"), f"windows.{option_id}.end_exclusive"
            )
            if start is not None and end is not None and end - start != timedelta(hours=hours):
                self.error(
                    "dns-health-window-boundary",
                    f"windows.{option_id} must span exactly {hours} hours",
                    path,
                )
            if retention_end is not None and end is not None and end != retention_end:
                self.error(
                    "dns-health-window-boundary",
                    f"windows.{option_id}.end_exclusive must equal retention.end_exclusive",
                    path,
                )
            window_coverage = validate_coverage(
                block.get("coverage"), f"windows.{option_id}.coverage", top_level=False
            )
            if coverage_status == "not_collected" and window_coverage.get("status") != "not_collected":
                self.error(
                    "dns-health-seed",
                    f"windows.{option_id} must remain not_collected with the structural seed",
                    path,
                )
            elif (
                coverage_status in {"partial", "complete"}
                and window_coverage.get("status") == "not_collected"
            ):
                self.error(
                    "dns-health-coverage-status",
                    f"windows.{option_id} cannot be not_collected after collection",
                    path,
                )
            if (
                coverage_status in {"partial", "complete"}
                and start is not None
                and end is not None
                and coverage_discovery_start is not None
                and coverage_discovery_end is not None
            ):
                expected_discovery_complete = (
                    coverage_discovery_start <= start
                    and coverage_discovery_end >= end
                )
                if (
                    window_coverage.get("discovery_complete")
                    != expected_discovery_complete
                ):
                    self.error(
                        "dns-health-discovery-window",
                        f"windows.{option_id}.coverage.discovery_complete disagrees with discovery bounds",
                        path,
                    )

            totals = exact_keys(block.get("totals"), totals_keys, f"windows.{option_id}.totals")
            numeric_totals: dict[str, int] = {}
            for total_field in totals_keys:
                value = totals.get(total_field)
                if not _is_nonnegative_int(value):
                    self.error(
                        "dns-health-total",
                        f"windows.{option_id}.totals.{total_field} must be a non-negative integer",
                        path,
                    )
                else:
                    numeric_totals[total_field] = value
            if len(numeric_totals) == len(totals_keys):
                if numeric_totals["huggingface_affected_jobs"] > numeric_totals["affected_jobs"]:
                    self.error(
                        "dns-health-total",
                        f"windows.{option_id} Hugging Face jobs exceed all affected jobs",
                        path,
                    )
                if numeric_totals["evidence_total"] != numeric_totals["affected_jobs"]:
                    self.error(
                        "dns-health-evidence-reconciliation",
                        f"windows.{option_id} evidence_total must equal affected_jobs",
                        path,
                    )
                if has_outcome_contract:
                    outcome_jobs = sum(
                        numeric_totals[field] for field in DNS_OUTCOME_COUNT_FIELDS
                    )
                    if outcome_jobs != numeric_totals["affected_jobs"]:
                        self.error(
                            "dns-health-outcome-reconciliation",
                            f"windows.{option_id} outcome jobs sum to {outcome_jobs}, affected_jobs={numeric_totals['affected_jobs']}",
                            path,
                        )
                if _is_nonnegative_int(window_coverage.get("positive_jobs")) and (
                    window_coverage["positive_jobs"] != numeric_totals["affected_jobs"]
                ):
                    self.error(
                        "dns-health-window-reconciliation",
                        f"windows.{option_id} positive_jobs disagrees with affected_jobs",
                        path,
                    )
                if previous_totals is not None:
                    monotonic_fields = (
                        "affected_jobs",
                        "episodes",
                        "huggingface_affected_jobs",
                        "evidence_total",
                    )
                    if has_outcome_contract:
                        monotonic_fields += DNS_OUTCOME_COUNT_FIELDS
                    for total_field in monotonic_fields:
                        if numeric_totals[total_field] < previous_totals[total_field]:
                            self.error(
                                "dns-health-window-monotonicity",
                                f"windows.{option_id}.{total_field} shrinks in a wider window",
                                path,
                            )
                previous_totals = numeric_totals

            rows = block.get("rows")
            if not isinstance(rows, list):
                self.error(
                    "dns-health-rows",
                    f"windows.{option_id}.rows must be a list",
                    path,
                )
                rows = []
            row_retention = publication_window_rows.get(option_id) or {}
            if row_retention and len(numeric_totals) == len(totals_keys):
                source_rows = row_retention.get("source")
                minimum_source_rows = max(
                    numeric_totals["queues"],
                    numeric_totals["nodes"],
                )
                maximum_source_rows = numeric_totals["affected_jobs"]
                if not (
                    isinstance(source_rows, int)
                    and minimum_source_rows <= source_rows <= maximum_source_rows
                ):
                    self.error(
                        "dns-health-publication-retention",
                        (
                            "publication_retention.window_rows."
                            f"{option_id}.source cannot reconcile with exact window "
                            "queue, node, and affected-job totals"
                        ),
                        path,
                    )
            rows_may_be_omitted = row_retention.get("omitted", 0) > 0
            if row_retention and row_retention.get("published") != len(rows):
                self.error(
                    "dns-health-publication-retention",
                    (
                        f"publication_retention.window_rows.{option_id}.published "
                        "does not match the emitted row count"
                    ),
                    path,
                )
            coordinates: list[tuple[str, str]] = []
            row_sums = {
                "affected_jobs": 0,
                "episodes": 0,
                "huggingface_affected_jobs": 0,
                "evidence_total": 0,
            }
            if has_outcome_contract:
                row_sums.update({field: 0 for field in DNS_OUTCOME_COUNT_FIELDS})
            row_lookup: dict[tuple[str, str], dict] = {}
            for index, raw_row in enumerate(rows):
                row = exact_keys(raw_row, row_keys, f"windows.{option_id}.rows[{index}]")
                queue = row.get("queue")
                node = row.get("node")
                safe_coordinate(queue, f"windows.{option_id}.rows[{index}].queue")
                safe_coordinate(node, f"windows.{option_id}.rows[{index}].node")
                safe_hardware(row.get("hardware"), f"windows.{option_id}.rows[{index}].hardware")
                queue_matches_hardware(
                    queue,
                    row.get("hardware"),
                    f"windows.{option_id}.rows[{index}]",
                )
                coordinate = (str(queue), str(node))
                coordinates.append(coordinate)
                if coordinate in row_lookup:
                    self.error(
                        "dns-health-row-duplicate",
                        f"windows.{option_id} repeats queue/node {coordinate!r}",
                        path,
                    )
                row_lookup[coordinate] = row
                valid_counts = True
                for count_field in row_sums:
                    value = row.get(count_field)
                    if not _is_nonnegative_int(value):
                        valid_counts = False
                        self.error(
                            "dns-health-row-count",
                            f"windows.{option_id}.rows[{index}].{count_field} must be non-negative",
                            path,
                        )
                    else:
                        row_sums[count_field] += value
                if valid_counts:
                    if row["affected_jobs"] <= 0 or row["episodes"] < row["affected_jobs"]:
                        self.error(
                            "dns-health-row-count",
                            f"windows.{option_id}.rows[{index}] must describe at least one DNS episode/job",
                            path,
                        )
                    if row["huggingface_affected_jobs"] > row["affected_jobs"]:
                        self.error(
                            "dns-health-row-count",
                            f"windows.{option_id}.rows[{index}] has too many Hugging Face jobs",
                            path,
                        )
                    if row["evidence_total"] != row["affected_jobs"]:
                        self.error(
                            "dns-health-evidence-reconciliation",
                            f"windows.{option_id}.rows[{index}] evidence_total must equal affected_jobs",
                            path,
                        )
                    if has_outcome_contract:
                        outcome_jobs = sum(
                            row[field] for field in DNS_OUTCOME_COUNT_FIELDS
                        )
                        if outcome_jobs != row["affected_jobs"]:
                            self.error(
                                "dns-health-outcome-reconciliation",
                                f"windows.{option_id}.rows[{index}] outcome jobs sum to {outcome_jobs}, affected_jobs={row['affected_jobs']}",
                                path,
                            )
            if coordinates != sorted(coordinates) or len(coordinates) != len(set(coordinates)):
                self.error(
                    "dns-health-row-order",
                    f"windows.{option_id} rows must be uniquely sorted by queue and node",
                    path,
                )
            if len(numeric_totals) == len(totals_keys):
                for total_field, row_sum in row_sums.items():
                    invalid_sum = (
                        row_sum > numeric_totals[total_field]
                        if rows_may_be_omitted
                        else numeric_totals[total_field] != row_sum
                    )
                    if invalid_sum:
                        self.error(
                            "dns-health-window-reconciliation",
                            (
                                f"windows.{option_id}.totals.{total_field}="
                                f"{numeric_totals[total_field]} but published rows sum to "
                                f"{row_sum}"
                            ),
                            path,
                        )
                visible_queues = len({queue for queue, _ in coordinates})
                invalid_queues = (
                    visible_queues > numeric_totals["queues"]
                    if rows_may_be_omitted
                    else visible_queues != numeric_totals["queues"]
                )
                if invalid_queues:
                    self.error(
                        "dns-health-window-reconciliation",
                        f"windows.{option_id}.totals.queues disagrees with rows",
                        path,
                    )
                visible_nodes = len({node for _, node in coordinates})
                invalid_nodes = (
                    visible_nodes > numeric_totals["nodes"]
                    if rows_may_be_omitted
                    else visible_nodes != numeric_totals["nodes"]
                )
                if invalid_nodes:
                    self.error(
                        "dns-health-window-reconciliation",
                        f"windows.{option_id}.totals.nodes disagrees with rows",
                        path,
                    )
            window_blocks[option_id] = {
                "start": start,
                "end": end,
                "totals": numeric_totals,
                "rows": row_lookup,
                "coverage": window_coverage,
                "rows_may_be_omitted": rows_may_be_omitted,
            }

        retained_coverage = window_blocks.get("720h", {}).get("coverage") or {}
        for coverage_field in (
            "status",
            "complete",
            "discovery_complete",
            *coverage_count_fields,
        ):
            if coverage.get(coverage_field) != retained_coverage.get(coverage_field):
                self.error(
                    "dns-health-coverage-reconciliation",
                    f"coverage.{coverage_field} disagrees with windows.720h.coverage.{coverage_field}",
                    path,
                )

        evidence = exact_keys(
            payload.get("evidence"),
            {"evidence_total", "shown", "truncated", "items"},
            "evidence",
        )
        evidence_total = evidence.get("evidence_total")
        shown = evidence.get("shown")
        truncated = evidence.get("truncated")
        items = evidence.get("items")
        for count_field, value in (("evidence_total", evidence_total), ("shown", shown)):
            if not _is_nonnegative_int(value):
                self.error(
                    "dns-health-evidence-count",
                    f"evidence.{count_field} must be a non-negative integer",
                    path,
                )
        if not isinstance(truncated, bool):
            self.error(
                "dns-health-evidence-count",
                "evidence.truncated must be a boolean",
                path,
            )
        if not isinstance(items, list):
            self.error("dns-health-evidence-items", "evidence.items must be a list", path)
            items = []
        if publication_evidence and publication_evidence.get("published") != len(items):
            self.error(
                "dns-health-publication-retention",
                "publication_retention.evidence.published does not match emitted evidence",
                path,
            )
        if (
            publication_evidence
            and _is_nonnegative_int(evidence_total)
            and publication_evidence.get("source") > evidence_total
        ):
            self.error(
                "dns-health-publication-retention",
                (
                    "publication_retention.evidence.source cannot exceed the "
                    "exact aggregate evidence total"
                ),
                path,
            )
        if _is_nonnegative_int(shown) and shown != len(items):
            self.error(
                "dns-health-evidence-count",
                f"evidence.shown={shown!r} but items contains {len(items)} rows",
                path,
            )
        if _is_nonnegative_int(shown) and shown > DNS_EVIDENCE_MAX_ITEMS:
            self.error(
                "dns-health-evidence-count",
                f"evidence.shown exceeds the {DNS_EVIDENCE_MAX_ITEMS}-item public cap",
                path,
            )
        if _is_nonnegative_int(evidence_total) and _is_nonnegative_int(shown):
            if shown > evidence_total or truncated != (shown < evidence_total):
                self.error(
                    "dns-health-evidence-count",
                    "evidence shown/total/truncated fields are inconsistent",
                    path,
                )
            retained_total = (
                window_blocks.get("720h", {}).get("totals", {}).get("evidence_total")
            )
            if retained_total is not None and evidence_total != retained_total:
                self.error(
                    "dns-health-evidence-reconciliation",
                    "top-level evidence_total disagrees with the 720h window",
                    path,
                )

        item_keys = {
            "id",
            "first_at",
            "last_at",
            "time_basis",
            "pipeline",
            "queue",
            "node",
            "hardware",
            "build_number",
            "job_id",
            "state",
            "episodes",
            "match_count",
            "signature_ids",
            "target_categories",
            "window_ids",
            "window_metrics",
        }
        seen_ids: set[str] = set()
        seen_jobs: set[tuple[str, str]] = set()
        evidence_order: list[tuple[str, str, str, int, str]] = []
        shown_by_window: dict[str, dict[tuple[str, str], dict[str, int]]] = {
            option_id: {} for option_id, _, _ in DNS_WINDOW_OPTIONS
        }
        for index, raw_item in enumerate(items):
            item = exact_keys(raw_item, item_keys, f"evidence.items[{index}]")
            item_id = item.get("id")
            if not isinstance(item_id, str) or re.fullmatch(r"[0-9a-f]{64}", item_id) is None:
                self.error(
                    "dns-health-evidence-id",
                    f"evidence.items[{index}].id must be a bounded lowercase hash",
                    path,
                )
            elif item_id in seen_ids:
                self.error(
                    "dns-health-evidence-duplicate",
                    f"evidence repeats id {item_id!r}",
                    path,
                )
            else:
                seen_ids.add(item_id)
            job_id = item.get("job_id")
            if not isinstance(job_id, str) or DNS_UUID_RE.fullmatch(job_id) is None:
                self.error(
                    "dns-health-job-id",
                    f"evidence.items[{index}].job_id must be a Buildkite UUID",
                    path,
                )
            first_at = utc_timestamp(item.get("first_at"), f"evidence.items[{index}].first_at")
            last_at = utc_timestamp(item.get("last_at"), f"evidence.items[{index}].last_at")
            if first_at is not None and last_at is not None:
                if first_at > last_at:
                    self.error(
                        "dns-health-evidence-time",
                        f"evidence.items[{index}] first_at is after last_at",
                        path,
                    )
                if (
                    retention_start is not None
                    and retention_end is not None
                    and (first_at < retention_start or last_at >= retention_end)
                ):
                    self.error(
                        "dns-health-evidence-time",
                        f"evidence.items[{index}] lies outside retained bounds",
                        path,
                    )
            if item.get("time_basis") not in DNS_TIME_BASES:
                self.error(
                    "dns-health-evidence-enum",
                    f"evidence.items[{index}].time_basis is unknown",
                    path,
                )
            pipeline = item.get("pipeline")
            if pipeline not in DNS_PIPELINES:
                self.error(
                    "dns-health-evidence-enum",
                    f"evidence.items[{index}].pipeline is unknown",
                    path,
                )
            if (
                isinstance(pipeline, str)
                and pipeline in DNS_PIPELINES
                and isinstance(job_id, str)
                and DNS_UUID_RE.fullmatch(job_id) is not None
            ):
                identity = (pipeline, job_id)
                if identity in seen_jobs:
                    self.error(
                        "dns-health-evidence-duplicate",
                        f"evidence repeats Buildkite job identity {identity!r}",
                        path,
                    )
                else:
                    seen_jobs.add(identity)
                expected_id = hashlib.sha256(
                    f"dns-evidence-v1\0{pipeline}\0{job_id}".encode()
                ).hexdigest()
                if item_id != expected_id:
                    self.error(
                        "dns-health-evidence-id",
                        f"evidence.items[{index}].id does not match its versioned job identity",
                        path,
                    )
            for coordinate_field in ("queue", "node"):
                safe_coordinate(
                    item.get(coordinate_field),
                    f"evidence.items[{index}].{coordinate_field}",
                )
            safe_hardware(item.get("hardware"), f"evidence.items[{index}].hardware")
            queue_matches_hardware(
                item.get("queue"),
                item.get("hardware"),
                f"evidence.items[{index}]",
            )
            build_number = item.get("build_number")
            if not _is_nonnegative_int(build_number) or build_number <= 0:
                self.error(
                    "dns-health-build-number",
                    f"evidence.items[{index}].build_number must be positive",
                    path,
                )
            if item.get("state") not in DNS_JOB_STATES:
                self.error(
                    "dns-health-evidence-enum",
                    f"evidence.items[{index}].state is unknown",
                    path,
                )
            if (
                isinstance(item.get("last_at"), str)
                and isinstance(item.get("first_at"), str)
                and isinstance(item.get("pipeline"), str)
                and _is_nonnegative_int(build_number)
                and isinstance(job_id, str)
            ):
                evidence_order.append(
                    (
                        item["last_at"],
                        item["first_at"],
                        item["pipeline"],
                        build_number,
                        job_id,
                    )
                )
            episodes = item.get("episodes")
            match_count = item.get("match_count")
            if (
                not _is_nonnegative_int(episodes)
                or episodes <= 0
                or not _is_nonnegative_int(match_count)
                or match_count < episodes
            ):
                self.error(
                    "dns-health-evidence-count",
                    f"evidence.items[{index}] must have match_count >= episodes > 0",
                    path,
                )

            def validate_enum_list(
                container: dict,
                field: str,
                allowed: set[str] | frozenset[str],
                *,
                label: str,
                require_order: tuple[str, ...] | None = None,
            ) -> list[str]:
                value = container.get(field)
                valid = (
                    isinstance(value, list)
                    and bool(value)
                    and all(isinstance(entry, str) and entry in allowed for entry in value)
                    and len(value) == len(set(value))
                )
                if valid and require_order is not None:
                    valid = value == [entry for entry in require_order if entry in value]
                if not valid:
                    self.error(
                        "dns-health-evidence-enum",
                        f"{label}.{field} is not a unique canonical enum list",
                        path,
                    )
                    return []
                return value

            item_label = f"evidence.items[{index}]"
            signatures = validate_enum_list(
                item,
                "signature_ids",
                DNS_SIGNATURE_IDS,
                label=item_label,
            )
            categories = validate_enum_list(
                item,
                "target_categories",
                frozenset(DNS_TARGET_CATEGORIES),
                label=item_label,
                require_order=DNS_TARGET_CATEGORIES,
            )
            option_order = tuple(option_id for option_id, _, _ in DNS_WINDOW_OPTIONS)
            window_ids = validate_enum_list(
                item,
                "window_ids",
                frozenset(option_order),
                label=item_label,
                require_order=option_order,
            )
            if signatures and signatures != sorted(signatures):
                self.error(
                    "dns-health-evidence-enum",
                    f"evidence.items[{index}].signature_ids must be sorted",
                    path,
                )
            if window_ids and "720h" not in window_ids:
                self.error(
                    "dns-health-evidence-window",
                    f"evidence.items[{index}] is retained but omits the 720h window",
                    path,
                )
            window_metrics = exact_keys(
                item.get("window_metrics"),
                set(window_ids),
                f"evidence.items[{index}].window_metrics",
            )
            if list(window_metrics) != window_ids:
                self.error(
                    "dns-health-evidence-window",
                    f"evidence.items[{index}].window_metrics keys must follow window_ids order",
                    path,
                )
            normalized_window_metrics: dict[str, dict[str, Any]] = {}
            metric_keys = {
                "first_at",
                "last_at",
                "episodes",
                "match_count",
                "signature_ids",
                "target_categories",
            }
            for window_id in window_ids:
                metric_label = f"evidence.items[{index}].window_metrics.{window_id}"
                metric = exact_keys(
                    window_metrics.get(window_id),
                    metric_keys,
                    metric_label,
                )
                metric_first = utc_timestamp(metric.get("first_at"), f"{metric_label}.first_at")
                metric_last = utc_timestamp(metric.get("last_at"), f"{metric_label}.last_at")
                if (
                    metric_first is not None
                    and metric_last is not None
                    and metric_first > metric_last
                ):
                    self.error(
                        "dns-health-evidence-time",
                        f"{metric_label}.first_at is after last_at",
                        path,
                    )
                metric_episodes = metric.get("episodes")
                metric_matches = metric.get("match_count")
                if (
                    not _is_nonnegative_int(metric_episodes)
                    or metric_episodes <= 0
                    or not _is_nonnegative_int(metric_matches)
                    or metric_matches < metric_episodes
                ):
                    self.error(
                        "dns-health-evidence-count",
                        f"{metric_label} must have match_count >= episodes > 0",
                        path,
                    )
                metric_signatures = validate_enum_list(
                    metric,
                    "signature_ids",
                    DNS_SIGNATURE_IDS,
                    label=metric_label,
                )
                metric_categories = validate_enum_list(
                    metric,
                    "target_categories",
                    frozenset(DNS_TARGET_CATEGORIES),
                    label=metric_label,
                    require_order=DNS_TARGET_CATEGORIES,
                )
                if metric_signatures and metric_signatures != sorted(metric_signatures):
                    self.error(
                        "dns-health-evidence-enum",
                        f"{metric_label}.signature_ids must be sorted",
                        path,
                    )
                window = window_blocks.get(window_id) or {}
                window_start = window.get("start")
                window_end = window.get("end")
                if (
                    metric_first is not None
                    and metric_last is not None
                    and window_start is not None
                    and window_end is not None
                    and not (
                        window_start <= metric_first <= metric_last < window_end
                    )
                ):
                    self.error(
                        "dns-health-evidence-window",
                        f"{metric_label} lies outside its selected window",
                        path,
                    )
                normalized_window_metrics[window_id] = {
                    "first_at": metric_first,
                    "last_at": metric_last,
                    "episodes": metric_episodes,
                    "match_count": metric_matches,
                    "signature_ids": metric_signatures,
                    "target_categories": metric_categories,
                }
            retained_metric = normalized_window_metrics.get("720h")
            if retained_metric is not None:
                retained_contract = {
                    "first_at": first_at,
                    "last_at": last_at,
                    "episodes": episodes,
                    "match_count": match_count,
                    "signature_ids": signatures,
                    "target_categories": categories,
                }
                if retained_metric != retained_contract:
                    self.error(
                        "dns-health-evidence-reconciliation",
                        f"evidence.items[{index}] top-level metrics must equal window_metrics.720h",
                        path,
                    )
            if last_at is not None and window_ids:
                expected_window_ids = [
                    window_id
                    for window_id in option_order
                    if (
                        window_blocks.get(window_id, {}).get("start") is not None
                        and window_blocks.get(window_id, {}).get("end") is not None
                        and window_blocks[window_id]["start"]
                        <= last_at
                        < window_blocks[window_id]["end"]
                    )
                ]
                if window_ids != expected_window_ids:
                    self.error(
                        "dns-health-evidence-window",
                        f"evidence.items[{index}].window_ids are not the exact retained-window subset",
                        path,
                    )
            coordinate = (str(item.get("queue")), str(item.get("node")))
            for window_id in window_ids:
                window = window_blocks.get(window_id) or {}
                lookup = window.get("rows") or {}
                if coordinate not in lookup and not window.get("rows_may_be_omitted"):
                    self.error(
                        "dns-health-evidence-window",
                        f"evidence.items[{index}] has no {window_id} queue/node rollup",
                        path,
                    )
                counts = shown_by_window[window_id]
                cell = counts.setdefault(
                    coordinate,
                    {
                        "affected_jobs": 0,
                        **{field: 0 for field in DNS_OUTCOME_COUNT_FIELDS},
                        "episodes": 0,
                        "huggingface_affected_jobs": 0,
                        "evidence_total": 0,
                    },
                )
                metric = normalized_window_metrics.get(window_id) or {}
                cell["affected_jobs"] += 1
                cell["evidence_total"] += 1
                outcome_field = DNS_OUTCOME_COUNT_FIELD_BY_STATE.get(item.get("state"))
                if outcome_field is not None:
                    cell[outcome_field] += 1
                if _is_nonnegative_int(metric.get("episodes")):
                    cell["episodes"] += metric["episodes"]
                cell["huggingface_affected_jobs"] += int(
                    "huggingface_hub" in (metric.get("target_categories") or [])
                )

        if evidence_order != sorted(evidence_order, reverse=True):
            self.error(
                "dns-health-evidence-order",
                "DNS evidence items must be ordered newest-first with deterministic tie-breaks",
                path,
            )

        for window_id, cells in shown_by_window.items():
            rows = window_blocks.get(window_id, {}).get("rows") or {}
            for coordinate, row in rows.items():
                visible = cells.get(
                    coordinate,
                    {
                        "affected_jobs": 0,
                        **{field: 0 for field in DNS_OUTCOME_COUNT_FIELDS},
                        "episodes": 0,
                        "huggingface_affected_jobs": 0,
                        "evidence_total": 0,
                    },
                )
                visible_count_fields = (
                    "affected_jobs",
                    "episodes",
                    "huggingface_affected_jobs",
                    "evidence_total",
                )
                if has_outcome_contract:
                    visible_count_fields += DNS_OUTCOME_COUNT_FIELDS
                for count_field in visible_count_fields:
                    expected = row.get(count_field)
                    observed = visible[count_field]
                    if _is_nonnegative_int(expected) and observed > expected:
                        self.error(
                            "dns-health-evidence-reconciliation",
                            f"{window_id} visible {count_field} exceeds rollup for {coordinate!r}",
                            path,
                        )
                    if (
                        truncated is False
                        and _is_nonnegative_int(expected)
                        and observed != expected
                    ):
                        self.error(
                            "dns-health-evidence-reconciliation",
                            f"{window_id} {count_field} does not match untruncated evidence for {coordinate!r}",
                            path,
                        )

        if coverage_status == "not_collected":
            seed_windows_valid = all(
                block.get("coverage", {}).get("status") == "not_collected"
                and not block.get("rows")
                and not any((block.get("totals") or {}).values())
                for block in window_blocks.values()
            )
            if (
                not seed_windows_valid
                or evidence_total != 0
                or shown != 0
                or truncated is not False
                or items
            ):
                self.error(
                    "dns-health-seed",
                    "not_collected structural seed must contain no observations or evidence",
                    path,
                )
            else:
                self.degradation(
                    "dns-health-not-collected",
                    "DNS health collection has not completed yet; counts are unavailable, not zero",
                    path,
                )
        elif coverage_status in {"partial", "complete"}:
            if generated_at is not None:
                age_hours = (datetime.now(timezone.utc) - generated_at).total_seconds() / 3600
                if age_hours > DNS_MAX_FRESH_AGE_HOURS:
                    if "dns_health" in self.fallback_surfaces():
                        self.warning(
                            "dns-health-stale-fallback",
                            f"DNS health fallback is {age_hours:.1f}h old",
                            path,
                        )
                    else:
                        self.degradation(
                            "dns-health-stale",
                            f"DNS health source is {age_hours:.1f}h old; maximum is {DNS_MAX_FRESH_AGE_HOURS}h",
                            path,
                        )
            if coverage_status == "partial":
                # The scanner is deliberately bounded and retains unvisited
                # work as pending.  That makes partial coverage an honest
                # property of an otherwise current, valid dataset rather than
                # a publication incident.  The DNS panel exposes the pending
                # counts and renders every aggregate as a lower bound.  Keep
                # stale, not-collected, malformed, and inconsistent payloads
                # on their stricter paths above.
                self.warning(
                    "dns-health-partial",
                    "DNS health coverage is partial; incomplete windows must not be interpreted as zero",
                    path,
                )

        self.report.metrics["dns_health"] = {
            "bytes": size,
            "generated_at": payload.get("generated_at"),
            "outcome_contract": payload.get("outcome_contract"),
            "outcome_breakdown_complete": (
                payload.get("outcome_contract") == DNS_OUTCOME_CONTRACT
            ),
            "coverage_status": coverage_status,
            "coverage_complete": coverage.get("complete"),
            "retention_hours": retention.get("hours"),
            "evidence_total": evidence_total,
            "evidence_shown": shown,
        }

    def audit_docker_builds(self, source_path: Path | None = None) -> None:
        """Validate the public ROCm docker build job dataset."""
        path_obj = source_path or (self.root / DOCKER_BUILDS_DATA_PATH)
        path = self.rel(path_obj)
        if not path_obj.is_file() or path_obj.is_symlink():
            self.error(
                "docker-builds-missing",
                "docker_builds.json must be a regular file",
                path,
            )
            return
        try:
            raw = path_obj.read_text()
            payload = json.loads(raw, parse_constant=_reject_nonfinite_json_constant)
        except (OSError, ValueError) as exc:
            self.error("docker-builds-json", f"Docker builds data is unreadable: {exc}", path)
            return

        size = len(raw.encode("utf-8"))
        if size > DOCKER_BUILDS_MAX_BYTES:
            self.error(
                "docker-builds-payload-budget",
                f"docker_builds.json is {size} bytes; limit is {DOCKER_BUILDS_MAX_BYTES}",
                path,
            )
        if DNS_SECRET_OR_URL_RE.search(raw):
            self.error(
                "docker-builds-secret-or-url",
                "Docker builds data contains a URL or secret marker",
                path,
            )
        problems = validate_docker_builds(payload)
        for problem in problems[:20]:
            self.error("docker-builds-schema", problem, path)
        if problems:
            return

        coverage_status = payload["coverage"]["status"]
        if coverage_status == "not_collected":
            if payload["jobs"]["n"]:
                self.error(
                    "docker-builds-schema",
                    "not_collected structural seed must contain no jobs",
                    path,
                )
            else:
                bootstrap = docker_builds_bootstrap.read_evidence(
                    os.environ.get(docker_builds_bootstrap.EVIDENCE_ENV),
                    now=datetime.now(timezone.utc),
                )
                if docker_builds_bootstrap.bootstrap_pending(bootstrap):
                    self.warning(
                        docker_builds_bootstrap.PENDING_CODE,
                        "Docker build bootstrap saved resumable progress "
                        f"({bootstrap['attempts']} of {bootstrap['max_attempts']} attempts); "
                        "durations are unavailable",
                        path,
                    )
                else:
                    state = bootstrap["state"] if bootstrap else "unobserved"
                    self.degradation(
                        "docker-builds-not-collected",
                        "Docker build collection has not completed yet "
                        f"(bootstrap {state}); durations are unavailable",
                        path,
                    )
        else:
            generated_at = _parse_timestamp(payload["generated_at"])
            age_hours = (
                (datetime.now(timezone.utc) - generated_at).total_seconds() / 3600
                if generated_at is not None
                else math.inf
            )
            if age_hours > DOCKER_BUILDS_MAX_FRESH_AGE_HOURS:
                if "docker_builds" in self.fallback_surfaces():
                    self.warning(
                        "docker-builds-stale-fallback",
                        f"Docker builds fallback is {age_hours:.1f}h old",
                        path,
                    )
                else:
                    self.degradation(
                        "docker-builds-stale",
                        f"Docker builds source is {age_hours:.1f}h old; "
                        f"maximum is {DOCKER_BUILDS_MAX_FRESH_AGE_HOURS}h",
                        path,
                    )

        self.report.metrics["docker_builds"] = {
            "bytes": size,
            "generated_at": payload["generated_at"],
            "coverage_status": coverage_status,
            "jobs": payload["jobs"]["n"],
        }

    def audit_frontend_contracts(self) -> None:
        active = (
            "docs/assets/js/utils.js",
            "docs/assets/js/publication-status.js",
            "docs/assets/js/dashboard-nav.js",
            "docs/assets/js/ops-v2.js",
        )
        retired = (
            "docs/assets/js/dashboard.js",
            "docs/assets/js/ci-health.js",
            "docs/assets/js/ci-analytics.js",
            "docs/assets/js/ci-perf-eval.js",
            "docs/assets/js/ci-queue.js",
            "docs/assets/js/ci-hotness.js",
            "docs/assets/js/ci-omni.js",
        )
        metrics: dict[str, bool] = {}
        for relpath in active:
            ok = (self.root / relpath).is_file()
            metrics[f"active:{Path(relpath).name}"] = ok
            if not ok:
                self.error(
                    "missing-active-frontend-asset",
                    f"Active frontend asset {relpath} is missing",
                    relpath,
                )
        for relpath in retired:
            ok = not (self.root / relpath).exists()
            metrics[f"retired:{Path(relpath).name}"] = ok
            if not ok:
                self.error(
                    "retired-frontend-asset",
                    f"Retired frontend asset {relpath} is still published",
                    relpath,
                )
        self.report.metrics["frontend_contracts"] = metrics

    def audit_workflows(self) -> None:
        workflows = sorted((self.root / ".github/workflows").glob("*.yml"))
        gh_pages_workflows: list[str] = []
        retired_producers = (
            "collect_gating_targets",
            "collect_gating_target_candidates",
            "collect_gating_proposals",
            "collect_group_changes",
            "collect_hotness",
        )
        cache_busting_build_commands = (
            "python scripts/build_site.py --cache-bust-index",
            # Deploy-only recovery executes the assembler with the exact
            # state-pinned virtualenv, including its separately reproduced
            # current and rollback candidates.
            '"$CANDIDATE_PYTHON" scripts/build_site.py --cache-bust-index',
            '"$ROLLBACK_VENV/bin/python" scripts/build_site.py --cache-bust-index',
            # The privileged PR preview runs the same trusted base-branch
            # assembler from an isolated checkout instead of executing the
            # pull request's copy of the script.
            "trusted-base/scripts/build_site.py --cache-bust-index",
        )
        for path in workflows:
            text = path.read_text(errors="ignore")
            commands = "\n".join(
                line for line in text.splitlines()
                if not line.lstrip().startswith("#")
            )
            for producer in retired_producers:
                if re.search(r"\b" + re.escape(producer) + r"\b", commands):
                    self.error(
                        "workflow-retired-producer",
                        f"{path.name} still references retired producer {producer}",
                        self.rel(path),
                    )
            if "peaceiris/actions-gh-pages" not in text:
                continue
            gh_pages_workflows.append(path.name)
            if "group: gh-pages-deploy" not in text:
                self.error(
                    "workflow-gh-pages-concurrency",
                    f"{path.name} deploys to gh-pages without the shared concurrency group",
                    self.rel(path),
                )
            if "cancel-in-progress: false" not in text:
                self.error(
                    "workflow-gh-pages-cancel",
                    f"{path.name} deploys to gh-pages without cancel-in-progress: false",
                    self.rel(path),
                )
            if not any(command in text for command in cache_busting_build_commands):
                self.error(
                    "workflow-cache-bust",
                    f"{path.name} deploys Pages without cache-busting index.html",
                    self.rel(path),
                )

        hourly = self.root / ".github/workflows/hourly-master.yml"
        text = hourly.read_text(errors="ignore") if hourly.exists() else ""

        def workflow_step_block(name: str) -> str:
            marker = f"      - name: {name}"
            start = text.find(marker)
            if start < 0:
                return ""
            candidates = [
                index
                for index in (
                    text.find("\n      - name:", start + len(marker)),
                    text.find("\n      - uses:", start + len(marker)),
                )
                if index >= 0
            ]
            end = min(candidates) if candidates else len(text)
            return text[start:end]

        ordered_tokens = [
            "name: Restore validated dashboard state",
            "name: Restore immutable runtime source indexes",
            "name: Collect vLLM/Omni AMD workload mappings",
            "name: Prepare private analytics cache key",
            "name: Restore private analytics build cache",
            "name: Collect CI data",
            "name: Save private CI roster cache",
            "name: Save private DNS classification cache",
            "name: Save resumable CI backfill checkpoint",
            "name: Collect AMD test matrix",
            "name: Refresh current main CI parity",
            "name: Validate current CI core before analytics",
            "name: Collect CI analytics",
            "name: Save private analytics build cache",
            "name: Save immutable runtime source checkpoint",
            "name: Live publication audit",
            "name: Enforce publication validation results",
            "python scripts/build_site.py --cache-bust-index",
        ]
        last = -1
        for token in ordered_tokens:
            idx = text.find(token)
            if idx < 0:
                self.error(
                    "workflow-hourly-step-missing",
                    f"hourly-master.yml missing {token!r}",
                    ".github/workflows/hourly-master.yml",
                )
                continue
            if idx <= last:
                self.error(
                    "workflow-hourly-step-order",
                    f"hourly-master.yml step {token!r} is out of order",
                    ".github/workflows/hourly-master.yml",
                )
            last = idx

        state_restore = workflow_step_block("Restore validated dashboard state")
        state_restore_commands = "\n".join(
            line
            for line in state_restore.splitlines()
            if not line.lstrip().startswith("#")
        )
        workflow_blocks = re.split(
            r"(?=^      - (?:name|uses):)", text, flags=re.MULTILINE
        )
        gh_pages_seed_blocks = [
            block for block in workflow_blocks if "origin/gh-pages" in block
        ]
        analytics_feedback_blocked = not any(
            re.search(
                r"\banalytics\.json\b",
                "\n".join(
                    line
                    for line in block.splitlines()
                    if not line.lstrip().startswith("#")
                ),
            )
            for block in gh_pages_seed_blocks
        )
        if not analytics_feedback_blocked:
            self.error(
                "workflow-public-analytics-feedback",
                (
                    "hourly-master.yml restores analytics.json from gh-pages; "
                    "the bounded public projection must never replace the full "
                    "private reliability input"
                ),
                ".github/workflows/hourly-master.yml",
            )
        state_boundary_ok = (
            re.search(
                r"\bpython\s*\\?\s*scripts/vllm/dashboard_state\.py\s+"
                r"validate-ref\b",
                state_restore_commands,
            )
            is not None
            and re.search(
                r"\bpython\s*\\?\s*scripts/vllm/dashboard_state\.py\s+"
                r"materialize\b",
                state_restore_commands,
            )
            is not None
            and '--ref "$CURRENT_STATE_SHA"' in state_restore_commands
            and "origin/gh-pages" not in state_restore_commands
        )
        if not state_boundary_ok:
            self.error(
                "workflow-public-analytics-boundary",
                (
                    "hourly-master.yml must restore the full analytics input only "
                    "through an exactly validated dashboard-state snapshot, never "
                    "from the public Pages branch"
                ),
                ".github/workflows/hourly-master.yml",
            )

        analytics_owner = next(
            (
                surface
                for surface, spec in SURFACE_SPECS.items()
                if _publication_spec_owns_path(spec, PRIVATE_ANALYTICS_DATA_PATH)
            ),
            None,
        )
        analytics_spec = next(
            (spec for spec in DATA_SPECS if spec.relpath == PRIVATE_ANALYTICS_DATA_PATH),
            None,
        )
        private_lineage_ok = (
            analytics_owner == "ci_analytics"
            and analytics_spec is not None
            and "scripts/vllm/collect_analytics.py" in analytics_spec.producers
        )
        if not private_lineage_ok:
            self.error(
                "private-analytics-lineage",
                (
                    "full analytics.json must remain selector-owned by ci_analytics and "
                    "covered by the private data audit"
                ),
                PRIVATE_ANALYTICS_DATA_PATH,
            )

        manifest_path = self.root / "config/public_data_manifest.json"
        try:
            manifest = json.loads(
                manifest_path.read_text(),
                parse_constant=_reject_nonfinite_json_constant,
            )
        except (OSError, ValueError):
            manifest = {}
        if not isinstance(manifest, dict):
            manifest = {}
        build_inputs = manifest.get("build_inputs")
        if not isinstance(build_inputs, list):
            build_inputs = []
        projected_files = manifest.get("projected_files")
        if not isinstance(projected_files, list):
            projected_files = []
        analytics_projection = next(
            (
                descriptor
                for descriptor in projected_files
                if isinstance(descriptor, dict)
                and descriptor.get("path") == PRIVATE_ANALYTICS_PATH
            ),
            None,
        )
        direct_public_files = {
            relative
            for field in ("required_files", "optional_files")
            for relative in (
                manifest.get(field) if isinstance(manifest.get(field), list) else []
            )
            if isinstance(relative, str)
        }
        projection_declared = (
            manifest.get("schema_version") == 2
            and PRIVATE_ANALYTICS_PATH in build_inputs
            and PRIVATE_ANALYTICS_PATH not in direct_public_files
            and isinstance(analytics_projection, dict)
            and analytics_projection.get("projector")
            == PUBLIC_ANALYTICS_PROJECTOR_ID
            and isinstance(analytics_projection.get("max_bytes"), int)
            and not isinstance(analytics_projection.get("max_bytes"), bool)
            and analytics_projection["max_bytes"] > 0
        )
        if not projection_declared:
            self.error(
                "public-analytics-projection",
                (
                    "public_data_manifest.json must retain analytics.json as a "
                    "private build input and declare its bounded public projection"
                ),
                "config/public_data_manifest.json",
            )

        build_site_path = self.root / "scripts/build_site.py"
        build_site_text = (
            build_site_path.read_text(errors="ignore")
            if build_site_path.exists()
            else ""
        )
        materialization_ok = (
            re.search(
                r"PUBLIC_ANALYTICS_PROJECTOR_ID\s*:\s*"
                r"compact_public_analytics_json",
                build_site_text,
            )
            is not None
            and re.search(
                r"materialize_projected_files\s*\(\s*DATA\s*,\s*"
                r"output_dir\s*/\s*['\"]data['\"]\s*,\s*manifest\s*,?\s*\)",
                build_site_text,
            )
            is not None
        )
        if not materialization_ok:
            self.error(
                "public-analytics-materialization",
                (
                    "build_site.py must materialize the declared analytics "
                    "projection through the registered projector"
                ),
                "scripts/build_site.py",
            )

        cache_prepare = workflow_step_block("Prepare private analytics cache key")
        cache_restore = workflow_step_block("Restore private analytics build cache")
        analytics_collect = workflow_step_block("Collect CI analytics")
        cache_save = workflow_step_block("Save private analytics build cache")
        cache_steps = (cache_prepare, cache_restore, analytics_collect, cache_save)
        cache_step_indexes = [text.index(block) for block in cache_steps] if all(
            cache_steps
        ) else []
        cache_ordered = bool(cache_step_indexes) and cache_step_indexes == sorted(
            cache_step_indexes
        )
        if not cache_ordered:
            self.error(
                "workflow-private-analytics-cache-order",
                (
                    "private analytics cache key/restore must precede analytics "
                    "collection and cache save must follow it"
                ),
                ".github/workflows/hourly-master.yml",
            )

        cache_key_ok = all(
            token in cache_prepare
            for token in (
                "id: analytics-cache-key",
                "CACHE_DAY=$(date -u +%Y-%m-%d)",
                "PRIOR_CACHE_DAY=$(date -u -d '1 day ago' +%Y-%m-%d)",
                f'CACHE_NAMESPACE="{PRIVATE_ANALYTICS_CACHE_VERSION}-${{{{ runner.os }}}}"',
                'echo "key=$CACHE_NAMESPACE-$CACHE_DAY-${{ github.run_id }}-'
                '${{ github.run_attempt }}"',
                'echo "current_day_prefix=$CACHE_NAMESPACE-$CACHE_DAY-"',
                'echo "prior_day_prefix=$CACHE_NAMESPACE-$PRIOR_CACHE_DAY-"',
            )
        )
        if not cache_key_ok:
            self.error(
                "workflow-private-analytics-cache-key",
                (
                    "private analytics cache needs a unique immutable key per "
                    "successful run plus current/prior UTC-day restore prefixes"
                ),
                ".github/workflows/hourly-master.yml",
            )

        cache_restore_action_ok = re.search(
            r"uses:\s*actions/cache/restore@(?:v6|[0-9a-f]{40}\s+#\s*v6)\s*$",
            cache_restore,
            flags=re.MULTILINE,
        ) is not None
        cache_restore_ok = cache_restore_action_ok and all(
            token in cache_restore
            for token in (
                "id: analytics-cache-restore",
                "continue-on-error: true",
                f"path: {PRIVATE_ANALYTICS_CACHE_PATH}",
                "key: ${{ steps.analytics-cache-key.outputs.key }}",
                "${{ steps.analytics-cache-key.outputs.current_day_prefix }}",
                "${{ steps.analytics-cache-key.outputs.prior_day_prefix }}",
            )
        )
        if not cache_restore_ok:
            self.error(
                "workflow-private-analytics-cache-restore",
                (
                    "private analytics cache restore must use actions/cache@v6, "
                    "the exact private path, and current/prior UTC-day prefixes"
                ),
                ".github/workflows/hourly-master.yml",
            )

        analytics_cache_signal_ok = all(
            token in analytics_collect
            for token in (
                "id: collect-analytics",
                "surface_is_current ci_analytics",
                'echo "cache_save=true"',
                'echo "cache_save=false"',
            )
        )
        cache_save_action_ok = re.search(
            r"uses:\s*actions/cache/save@(?:v6|[0-9a-f]{40}\s+#\s*v6)\s*$",
            cache_save,
            flags=re.MULTILINE,
        ) is not None
        cache_save_ok = analytics_cache_signal_ok and cache_save_action_ok and all(
            token in cache_save
            for token in (
                "steps.collect-analytics.outputs.cache_save == 'true'",
                "continue-on-error: true",
                f"path: {PRIVATE_ANALYTICS_CACHE_PATH}",
                "key: ${{ steps.analytics-cache-key.outputs.key }}",
            )
        )
        if not cache_save_ok:
            self.error(
                "workflow-private-analytics-cache-save",
                (
                    "private analytics cache may be saved only after successful "
                    "analytics collection under that run's unique immutable key"
                ),
                ".github/workflows/hourly-master.yml",
            )

        if PRIVATE_ANALYTICS_CACHE_BOUNDARY_MARKER not in text:
            self.error(
                "workflow-private-analytics-cache-boundary",
                "hourly-master.yml must document the private analytics cache boundary",
                ".github/workflows/hourly-master.yml",
            )
        durable_seed_blocks = [
            block
            for block in workflow_blocks
            if "origin/gh-pages" in block
            or "dashboard_state.py materialize" in block
            or "origin/dashboard-state" in block
        ]
        cache_feedback_blocked = not any(
            token in "\n".join(
                line
                for line in block.splitlines()
                if not line.lstrip().startswith("#")
            )
            for block in durable_seed_blocks
            for token in (
                PRIVATE_ANALYTICS_CACHE_PATH,
                PRIVATE_ANALYTICS_CACHE_VERSION,
            )
        )
        if not cache_feedback_blocked:
            self.error(
                "workflow-private-analytics-cache-feedback",
                (
                    "the private analytics cache must never be restored from a "
                    "durable dashboard baseline or the public gh-pages branch"
                ),
                ".github/workflows/hourly-master.yml",
            )

        workflow_commands = "\n".join(
            line
            for line in text.splitlines()
            if not line.lstrip().startswith("#")
        )
        cache_staging_blocked = (
            re.search(
                r"\bgit\s+add\s+(?:[^\n]*\s)?(?:-f|--force)\b",
                workflow_commands,
            )
            is None
            and re.search(
                r"\bgit\s+add\b[^\n]*"
                + re.escape(PRIVATE_ANALYTICS_CACHE_PATH),
                workflow_commands,
            )
            is None
            and re.search(
                r"\bgit\s+add\s+\\[\s\S]{0,2000}?"
                + re.escape(PRIVATE_ANALYTICS_CACHE_PATH),
                workflow_commands,
            )
            is None
        )
        if not cache_staging_blocked:
            self.error(
                "workflow-private-analytics-cache-staging",
                "hourly-master.yml must never force-add or explicitly stage the cache",
                ".github/workflows/hourly-master.yml",
            )

        gitignore_path = self.root / ".gitignore"
        gitignore_lines = {
            line.strip()
            for line in (
                gitignore_path.read_text(errors="ignore").splitlines()
                if gitignore_path.exists()
                else []
            )
            if line.strip() and not line.lstrip().startswith("#")
        }
        cache_ignored = "data/vllm/ci/.cache/" in gitignore_lines
        if not cache_ignored:
            self.error(
                "private-analytics-cache-ignore",
                "the private analytics cache directory must remain gitignored",
                ".gitignore",
            )

        manifest_exact_paths = {
            relative
            for field in (
                "required_files",
                "optional_files",
                "build_inputs",
                "generated_files",
            )
            for relative in (
                manifest.get(field) if isinstance(manifest.get(field), list) else []
            )
            if isinstance(relative, str)
        }
        manifest_exact_paths.update(
            descriptor["path"]
            for descriptor in projected_files
            if isinstance(descriptor, dict) and isinstance(descriptor.get("path"), str)
        )
        cache_manifest_exposed = any(
            relative == PRIVATE_ANALYTICS_CACHE_MANIFEST_PATH
            or relative.startswith(f"{PRIVATE_ANALYTICS_CACHE_MANIFEST_PATH}/")
            or PRIVATE_ANALYTICS_CACHE_MANIFEST_PATH.startswith(
                f"{relative.rstrip('/')}/"
            )
            for relative in manifest_exact_paths
        ) or any(
            PurePosixPath(PRIVATE_ANALYTICS_CACHE_SAMPLE).match(pattern)
            for pattern in (
                manifest.get("optional_globs")
                if isinstance(manifest.get("optional_globs"), list)
                else []
            )
            if isinstance(pattern, str)
        )
        cache_never_published = any(
            PurePosixPath(PRIVATE_ANALYTICS_CACHE_SAMPLE).match(pattern)
            for pattern in (
                manifest.get("never_publish_patterns")
                if isinstance(manifest.get("never_publish_patterns"), list)
                else []
            )
            if isinstance(pattern, str)
        )
        if cache_manifest_exposed or not cache_never_published:
            self.error(
                "private-analytics-cache-publication",
                (
                    "the analytics cache must be absent from public/build inputs "
                    "and covered by an effective never-publish pattern"
                ),
                "config/public_data_manifest.json",
            )

        deploy_pages = self.root / ".github/workflows/deploy-pages.yml"
        deploy_text = deploy_pages.read_text(errors="ignore") if deploy_pages.exists() else ""
        forbidden_ci_writes = [
            "ci_health.json",
            "parity_report.json",
            "analytics.json",
            "amd_test_matrix.json",
            "group_changes.json",
        ]
        for name in forbidden_ci_writes:
            if re.search(r">\s*data/vllm/ci/" + re.escape(name), deploy_text):
                self.error(
                    "workflow-stale-gh-pages-sync",
                    f"deploy-pages.yml can overwrite {name} from gh-pages",
                    ".github/workflows/deploy-pages.yml",
                )

        self.report.metrics["workflows"] = {
            "workflow_count": len(workflows),
            "gh_pages_workflows": gh_pages_workflows,
            "private_analytics_surface": analytics_owner,
            "public_analytics_projection_declared": projection_declared,
            "public_analytics_feedback_blocked": analytics_feedback_blocked,
            "private_analytics_cache_ordered": cache_ordered,
            "private_analytics_cache_key_valid": cache_key_ok,
            "private_analytics_cache_feedback_blocked": cache_feedback_blocked,
            "private_analytics_cache_gitignored": cache_ignored,
            "private_analytics_cache_never_published": cache_never_published,
        }


def run_audit(root: Path = ROOT) -> AuditReport:
    return DashboardAudit(root).run()


def accept_published_tolerated(report: AuditReport, root: Path = ROOT) -> None:
    """Downgrade the findings the selector already published as tolerated.

    A later audit of that state, such as deploy-only recovery, then agrees
    with the selection that published it.
    """
    try:
        state = json.loads((root / PUBLICATION_STATE_RELATIVE).read_text())
    except (OSError, ValueError):
        return
    accepted = published_tolerated_findings(state)
    for finding in report.errors:
        if (
            tolerable_finding(finding)
            and tolerated_finding_identity(finding.as_dict()) in accepted
        ):
            finding.severity = "degradation"


def audit_dns_dependency_smoke() -> AuditReport:
    """Exercise isolated DNS validation without requiring a migrated dataset."""
    import tempfile
    from vllm.ci.dns_failures import RETENTION_HOURS, build_public_output, empty_state

    clock = datetime.now(timezone.utc).replace(microsecond=0)
    payload = build_public_output(empty_state(clock, clock - timedelta(hours=RETENTION_HOURS)))
    with tempfile.TemporaryDirectory(prefix="dns-validator-smoke-") as directory:
        path = Path(directory) / "dns_failures.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        audit = DashboardAudit(ROOT)
        audit.audit_dns_failures(path)
    # Synthetic dependency evidence is never runtime observation evidence.
    audit.report.metrics = {"dns_dependency_smoke": {"schema_version": payload["schema_version"]}}
    return audit.report


def format_text(report: AuditReport) -> str:
    lines = [
        "Dashboard data audit",
        f"Errors: {len(report.errors)}",
        f"Degradations: {len(report.degradations)}",
        f"Warnings: {len(report.warnings)}",
    ]
    for severity, findings in (
        ("ERROR", report.errors),
        ("DEGRADATION", report.degradations),
        ("WARN", report.warnings),
    ):
        if not findings:
            continue
        lines.append("")
        lines.append(severity)
        for finding in findings:
            path = f" [{finding.path}]" if finding.path else ""
            lines.append(f"- {finding.code}{path}: {finding.message}")
    lines.append("")
    lines.append("Key metrics")
    for key in sorted(report.metrics):
        lines.append(f"- {key}: {json.dumps(report.metrics[key], sort_keys=True, default=str)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit generated dashboard data and contracts")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    focused = parser.add_mutually_exclusive_group()
    focused.add_argument(
        "--dns-only",
        action="store_true",
        help="Validate only the DNS health aggregate",
    )
    focused.add_argument(
        "--dns-dependency-smoke",
        action="store_true",
        help="Exercise isolated DNS validator dependencies using temporary synthetic data",
    )
    focused.add_argument(
        "--queue-lifecycle-only",
        action="store_true",
        help="Validate only the retained queue lifecycle aggregate",
    )
    focused.add_argument(
        "--docker-builds-only",
        action="store_true",
        help="Validate only the ROCm docker builds aggregate",
    )
    focused.add_argument(
        "--queue-only",
        action="store_true",
        help="Validate only the live queue history and job evidence",
    )
    focused.add_argument(
        "--ci-core-only",
        action="store_true",
        help="Validate raw current CI health, AMD matrix, and source parity before analytics",
    )
    focused.add_argument(
        "--code-contract",
        action="store_true",
        help="Validate only code, workflow and config contracts (no generated data)",
    )
    parser.add_argument(
        "--publication-gate",
        action="store_true",
        help="Return nonzero only for findings that must never be published",
    )
    parser.add_argument(
        "--dns-path",
        type=Path,
        help="DNS aggregate path for --dns-only (defaults to the repository dataset)",
    )
    parser.add_argument(
        "--queue-lifecycle-path",
        type=Path,
        help=(
            "queue lifecycle aggregate path for --queue-lifecycle-only "
            "(defaults to the repository dataset)"
        ),
    )
    parser.add_argument(
        "--docker-builds-path",
        type=Path,
        help=(
            "docker builds aggregate path for --docker-builds-only "
            "(defaults to the repository dataset)"
        ),
    )
    parser.add_argument(
        "--strict-warnings",
        action="store_true",
        help="Return nonzero when warnings are present",
    )
    args = parser.parse_args(argv)

    if args.dns_path is not None and not args.dns_only:
        parser.error("--dns-path requires --dns-only")
    if args.queue_lifecycle_path is not None and not args.queue_lifecycle_only:
        parser.error("--queue-lifecycle-path requires --queue-lifecycle-only")
    if args.docker_builds_path is not None and not args.docker_builds_only:
        parser.error("--docker-builds-path requires --docker-builds-only")
    if args.dns_dependency_smoke:
        report = audit_dns_dependency_smoke()
    elif args.dns_only:
        # An explicitly supplied aggregate is a standalone candidate, not a
        # member of the previously attested publication. Other sources may
        # already have been refreshed; baseline fallback waivers do not apply.
        audit = DashboardAudit(ROOT, allow_publication_fallback=args.dns_path is None)
        audit.audit_dns_failures(args.dns_path)
        report = audit.report
    elif args.queue_lifecycle_only:
        audit = DashboardAudit(ROOT)
        audit.check(
            "audit_queue_lifecycle",
            ("queue_lifecycle",),
            source_path=args.queue_lifecycle_path,
            require_current_scope=True,
        )
        report = audit.report
    elif args.docker_builds_only:
        audit = DashboardAudit(
            ROOT, allow_publication_fallback=args.docker_builds_path is None
        )
        audit.audit_docker_builds(args.docker_builds_path)
        report = audit.report
    elif args.queue_only:
        audit = DashboardAudit(ROOT)
        audit.audit_queue_data(validate_derived=True, require_current_scope=True)
        report = audit.report
    elif args.ci_core_only:
        audit = DashboardAudit(ROOT, allow_publication_fallback=False)
        audit.check("audit_ci_core", ("ci_core",))
        report = audit.report
    elif args.code_contract:
        report = DashboardAudit(ROOT).run_code_contract()
    else:
        report = run_audit(ROOT)
        accept_published_tolerated(report, ROOT)
    if args.format == "json":
        print(json.dumps(report.as_dict(), indent=2, sort_keys=True, default=str))
    else:
        print(format_text(report))

    if args.publication_gate:
        return int(any(f.code in GLOBAL_FINDING_CODES for f in report.errors))
    if report.errors and all(
        f.code in INCONCLUSIVE_FINDING_CODES for f in report.errors
    ):
        return INCONCLUSIVE_EXIT_CODE
    if (
        report.errors
        or (args.strict_warnings and report.warnings)
        or (args.dns_only and args.dns_path is not None and report.degradations)
        or (
            args.docker_builds_only
            and args.docker_builds_path is not None
            and report.degradations
        )
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
