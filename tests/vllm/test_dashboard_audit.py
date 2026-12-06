"""Regression tests for the cross-surface dashboard data audit."""

# cspell:ignore xoxb

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from vllm import audit_dashboard_data as audit_module
from vllm import build_operations_snapshot as operations_module
from vllm import build_queue_section as queue_section_module
from vllm import collect_queue_lifecycle as queue_lifecycle
from vllm.collect_amd_test_matrix import (
    AMD_TEST_MATRIX_MAX_BYTES,
    MI355_SENSITIVE_RULES,
    bounded_matrix_payload,
    pretty_json_bytes,
)
from vllm.audit_dashboard_data import (
    DATA_SPECS,
    ROOT,
    AuditReport,
    DashboardAudit,
    Finding,
    _buildkite_url_matches,
    format_text,
    run_audit,
)
from vllm.publication_surfaces import (
    CI_GATING_SURFACE_SPEC,
    LEGACY_CI_SURFACE_SPEC,
    PRE_ANALYTICS_CI_CORE_SURFACE_SPEC,
    PRE_ANALYTICS_CI_GATING_SURFACE_SPEC,
    PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION,
    PRE_QUEUE_SPLIT_SURFACE_SPEC,
    SurfaceSpec,
)


def _best_hardware_audit_fixture():
    source_url = "https://example.invalid/test-amd.yaml"

    def cell(label, state, arch):
        return {
            "exists": True,
            "latest_matched": True,
            "latest_state": state,
            "latest_url": None,
            "latest_build_number": 123,
            "primary_label": label,
            "variants": [{
                "label": label,
                "agent_pool": f"{arch}_1",
                "entries": [],
            }],
        }

    generic_row = {
        "id": "row-generic",
        "title": "Generic Test",
        "canonical_title": "Generic Test",
        "command_fingerprint": "commands-generic",
        "commands": ["pytest tests/generic"],
        "health_memberships": {
            "mi300": "gate-generic",
            "mi355": "gate-generic",
        },
        "cells": {
            "mi300": cell("Generic Test", "failed", "mi300"),
            "mi355": cell("Generic Test", "passed", "mi355"),
        },
    }
    kernel_row = {
        "id": "row-kernel",
        "title": "Kernels Attention Test",
        "canonical_title": "Kernels Attention Test",
        "command_fingerprint": "commands-kernel",
        "commands": ["pytest kernels/attention"],
        "health_memberships": {
            "mi300": "gate-kernel-base",
            "mi355": "gate-kernel-mi355",
        },
        "cells": {
            "mi300": cell("Kernels Attention Test", "passed", "mi300"),
            "mi355": cell("Kernels Attention Test", "soft_fail", "mi355"),
        },
    }
    rows = [generic_row, kernel_row]

    def member(row, arch):
        source = row["cells"][arch]
        return {
            "row_id": row["id"],
            "title": row["title"],
            "architecture": arch,
            "label": source["primary_label"],
            "state": source["latest_state"],
            "optional": False,
            "agent_pool": f"{arch}_1",
            "agent_pools": [f"{arch}_1"],
            "command_fingerprint": row["command_fingerprint"],
            "commands": row["commands"],
            "source_url": source_url,
            "url": source["latest_url"],
            "latest_url": source["latest_url"],
            "latest_matched": True,
            "build_number": 123,
            "variants": [{
                "label": source["primary_label"],
                "agent_pool": f"{arch}_1",
                "optional": False,
                "parallelism": 1,
                "state": source["latest_state"],
                "url": source["latest_url"],
            }],
        }

    health_groups = [
        {
            "id": "gate-generic",
            "title": "Generic Test",
            "status": "passing",
            "is_passing": True,
            "gate_kind": "generic_best_hardware",
            "classification_reason": "generic family; best route passes",
            "architectures": ["mi300", "mi355"],
            "member_row_ids": ["row-generic"],
            "members": [
                member(generic_row, "mi300"),
                member(generic_row, "mi355"),
            ],
        },
        {
            "id": "gate-kernel-base",
            "title": "Kernels Attention Test",
            "status": "passing",
            "is_passing": True,
            "gate_kind": "generic_best_hardware",
            "classification_reason": "generic base gate",
            "architectures": ["mi300"],
            "member_row_ids": ["row-kernel"],
            "members": [member(kernel_row, "mi300")],
        },
        {
            "id": "gate-kernel-mi355",
            "title": "Kernels Attention Test — MI355",
            "status": "failed",
            "is_passing": False,
            "gate_kind": "mi355_sensitive",
            "classification_reason": "architecture-sensitive kernel gate",
            "architectures": ["mi355"],
            "member_row_ids": ["row-kernel"],
            "members": [member(kernel_row, "mi355")],
        },
    ]
    best_summary = {
        "health_group_count": 3,
        "included_groups": 3,
        "passing_groups": 2,
        "failed_only_groups": 1,
        "mixed_groups": 0,
        "failing_groups": 1,
        "waiting_groups": 0,
        "unknown_groups": 0,
        "resolved_groups": 3,
        "generic_groups": 2,
        "generic_group_count": 2,
        "mi355_sensitive_groups": 1,
        "mi355_sensitive_group_count": 1,
        "pass_percentage": 66.7,
        "group_ids": [group["id"] for group in health_groups],
    }
    matrix = {
        "source": {"yaml_url": source_url},
        "summary": {
            "health_group_count": 3,
            "health_policies": {"best_hardware": best_summary},
        },
        "health_groups": health_groups,
        "best_hardware_policy": {
            "mi355_sensitive_rules": [{
                "title": "Kernels Attention Test",
                "reason": "architecture-sensitive kernel gate",
            }],
            "generic_alias_rules": [],
            "mi355_classification": [
                {
                    "row_id": "row-generic",
                    "title": "Generic Test",
                    "label": "Generic Test",
                    "classification": "generic_replica",
                    "reason": "generic family; best route passes",
                    "health_group_id": "gate-generic",
                },
                {
                    "row_id": "row-kernel",
                    "title": "Kernels Attention Test",
                    "label": "Kernels Attention Test",
                    "classification": "separate_gate",
                    "reason": "architecture-sensitive kernel gate",
                    "health_group_id": "gate-kernel-mi355",
                },
            ],
        },
        "rows": rows,
    }
    return matrix


def test_best_hardware_audit_reconciles_best_of_and_sensitive_gates(tmp_path):
    matrix = _best_hardware_audit_fixture()
    audit = DashboardAudit(tmp_path)

    metrics = audit.audit_best_hardware_health_groups(
        matrix,
        matrix["rows"],
        matrix["summary"],
    )

    assert not audit.report.errors
    assert metrics == {
        "available": True,
        "health_groups": 3,
        "passing_groups": 2,
        "failing_groups": 1,
        "waiting_groups": 0,
        "unknown_groups": 0,
        "generic_groups": 2,
        "mi355_sensitive_groups": 1,
        "classified_mi355_cells": 2,
        "owned_hardware_cells": 4,
        "pass_percentage": 66.7,
    }


def test_best_hardware_audit_rejects_duplicate_or_missing_cell_ownership(tmp_path):
    matrix = _best_hardware_audit_fixture()
    duplicate = copy.deepcopy(matrix["health_groups"][0]["members"][0])
    matrix["health_groups"][1]["members"].append(duplicate)
    audit = DashboardAudit(tmp_path)

    audit.audit_best_hardware_health_groups(
        matrix,
        matrix["rows"],
        matrix["summary"],
    )

    assert "matrix-best-hardware-cell-ownership" in {
        finding.code for finding in audit.report.errors
    }


def test_best_hardware_audit_rejects_summary_source_and_classifier_drift(tmp_path):
    matrix = _best_hardware_audit_fixture()
    matrix["summary"]["health_policies"]["best_hardware"]["passing_groups"] = 3
    matrix["health_groups"][0]["members"][0]["commands"] = ["pytest wrong"]
    matrix["best_hardware_policy"]["mi355_classification"].pop()
    audit = DashboardAudit(tmp_path)

    audit.audit_best_hardware_health_groups(
        matrix,
        matrix["rows"],
        matrix["summary"],
    )

    codes = {finding.code for finding in audit.report.errors}
    assert {
        "matrix-best-hardware-summary",
        "matrix-best-hardware-member-source",
        "matrix-best-hardware-classification",
    } <= codes


def _execution_alias_audit_fixture():
    from vllm.collect_amd_test_matrix import build_matrix, parse_steps

    definitions = [
        {"label": ":amd: (MI300) New API name", "agent_pool": "mi300_1", "commands": ["pytest -v -s tests/api/"]},
        {"label": ":amd: (MI355) Another API name", "agent_pool": "mi355_1", "commands": ["pytest -v -s tests/api"]},
    ]
    steps, architectures = parse_steps(json.dumps({"steps": definitions}))
    return build_matrix(steps, architectures, {}, None, {}, {}, [], "https://example.invalid/test-amd.yaml")


def test_execution_alias_audit_accepts_changed_titles_and_absent_old_rules(tmp_path):
    matrix = _execution_alias_audit_fixture()
    audit = DashboardAudit(tmp_path)
    audit.audit_best_hardware_health_groups(matrix, matrix["rows"], matrix["summary"])
    assert not audit.report.errors


def test_execution_alias_audit_uses_group_ids_for_repeated_titles_and_bounded_detail(tmp_path):
    from vllm.collect_amd_test_matrix import build_matrix, parse_steps

    definitions = [
        {"label": f":amd: ({arch}) Shared title", "agent_pool": f"{arch.lower()}_1", "commands": [f"pytest -v -s tests/{target}" + ("/" if arch == "MI300" else "")]}
        for target in ["api", "models"] for arch in ["MI300", "MI355"]
    ]
    steps, architectures = parse_steps(json.dumps({"steps": definitions}))
    matrix = build_matrix(steps, architectures, {}, None, {}, {}, [], "https://example.invalid/test-amd.yaml")
    assert len(matrix["best_hardware_policy"]["generic_alias_rules"]) == 2
    assert {rule["title"] for rule in matrix["best_hardware_policy"]["generic_alias_rules"]} == {"Shared title"}
    audit = DashboardAudit(tmp_path)
    audit.audit_best_hardware_health_groups(matrix, matrix["rows"], matrix["summary"])
    assert not audit.report.errors

    for row in matrix["rows"]:
        row["_retention_regression_padding"] = "x" * 30_000
    bounded = bounded_matrix_payload(matrix, max_bytes=100_000)
    assert len(bounded["health_groups"]) == 1
    audit = DashboardAudit(tmp_path)
    stats = audit.matrix_cell_stats(bounded)
    view, summary, partial = audit.amd_matrix_audit_view(bounded, stats)
    assert partial
    audit.audit_best_hardware_health_groups(view, view["rows"], summary)
    assert not audit.report.errors


@pytest.mark.parametrize("tamper", ["commands", "working_dir", "topology", "fingerprint", "missing_rule", "duplicate_rule", "unknown_policy"])
def test_execution_alias_audit_requires_matching_complete_evidence(tmp_path, tamper):
    matrix = _execution_alias_audit_fixture()
    policy = matrix["best_hardware_policy"]
    if tamper == "commands":
        matrix["rows"][1]["execution_identity"]["commands"] = ["pytest tests/different"]
    elif tamper == "working_dir":
        matrix["rows"][1]["execution_identity"]["working_dir"] = "/different/workspace"
    elif tamper == "topology":
        matrix["rows"][1]["cells"]["mi355"]["variants"][0]["agent_pool"] = "mi355_4"
        matrix["rows"][1]["cells"]["mi355"]["variants"][0]["entries"][0]["agent_pool"] = "mi355_4"
    elif tamper == "fingerprint":
        policy["generic_alias_rules"][0]["execution_fingerprint"] = "execution-forged"
    elif tamper == "missing_rule":
        policy["generic_alias_rules"] = []
    elif tamper == "duplicate_rule":
        policy["generic_alias_rules"] *= 2
    else:
        policy["generic_alias_match_policy"] = "unknown-future-policy"
    audit = DashboardAudit(tmp_path)
    audit.audit_best_hardware_health_groups(matrix, matrix["rows"], matrix["summary"])
    assert "matrix-best-hardware-policy-rules" in {finding.code for finding in audit.report.errors}


def test_execution_alias_audit_preserves_sensitive_gate_after_rename(tmp_path):
    from vllm.collect_amd_test_matrix import build_matrix, parse_steps

    steps, architectures = parse_steps(json.dumps({"steps": [
        {"label": f":amd: ({arch}) Renamed Quantization", "agent_pool": f"{arch.lower()}_1", "working_dir": "/vllm-workspace/tests", "commands": ["pytest -v -s kernels/quantization"],
         "definition_id": f".buildkite/test_areas/kernels.yaml#amd-native-quantization-kernels-{arch.lower()}"}
        for arch in ["MI300", "MI355"]
    ]}))
    matrix = build_matrix(steps, architectures, {}, None, {}, {}, [], "https://example.invalid/test-amd.yaml")
    audit = DashboardAudit(tmp_path)
    audit.audit_best_hardware_health_groups(matrix, matrix["rows"], matrix["summary"])
    assert not audit.report.errors
    unmatched = [f for f in audit.report.warnings if f.code == "matrix-mi355-sensitive-rule-unmatched"]
    assert len(unmatched) == len(MI355_SENSITIVE_RULES) - 1
    matrix["best_hardware_policy"]["mi355_classification"][0]["classification"] = "generic_replica"
    audit = DashboardAudit(tmp_path)
    audit.audit_best_hardware_health_groups(matrix, matrix["rows"], matrix["summary"])
    assert "matrix-best-hardware-policy-rules" in {finding.code for finding in audit.report.errors}


def _production_shaped_compacted_matrix(*, max_bytes=AMD_TEST_MATRIX_MAX_BYTES):
    from vllm.collect_amd_test_matrix import build_matrix, parse_steps

    definitions = [
        {
            "label": f":amd: ({arch.upper()}) Workload {index}",
            "agent_pool": f"{arch}_1",
            "commands": [f"pytest tests/workload_{index}.py"],
            "source_file": ".buildkite/test_areas/example.yaml",
            "key": f"workload-{index}-{arch}",
            "definition_id": f".buildkite/test_areas/example.yaml#workload-{index}-{arch}",
            "source_url": "https://github.com/vllm-project/vllm/blob/"
            + "a" * 40
            + "/.buildkite/test_areas/example.yaml",
        }
        for index in range(100)
        for arch in ("mi300", "mi355")
    ]
    steps, arches = parse_steps(json.dumps({"steps": definitions}))
    source = build_matrix(steps, arches, {}, None, {}, {}, [], "https://example.invalid/main-ci.yaml")
    source["source"].update({"pipeline": "ci", "definition_source": "main_ci_inline_and_native_amd", "job_scope": "amd_gpu", "hardware_scope": "amd_mi_gpu",
                             "commit_sha": "a" * 40, "runtime_source_commit_sha": None})
    for row in source["rows"]:
        row["_retention_regression_padding"] = "x" * 30_000
    return source, bounded_matrix_payload(source, max_bytes=max_bytes)


def _audit_substituted_matrix(payload):
    audit = DashboardAudit(ROOT)
    def load_json(relpath, default):
        if relpath == "data/vllm/ci/amd_test_matrix.json": return payload
        if relpath == "data/vllm/ci/analytics.json": return {"ci": {"builds": []}}
        if relpath == "data/vllm/ci/ci_health.json": return {}
        if relpath == "data/vllm/ci/parity_report.json": return {"job_groups": []}
        return default
    audit.load_json = load_json
    audit.audit_amd_matrix()
    return audit.report


def test_matrix_audit_accepts_actual_source_compaction_as_incomplete_detail():
    source, bounded = _production_shaped_compacted_matrix()

    assert len(pretty_json_bytes(source)) > AMD_TEST_MATRIX_MAX_BYTES
    assert len(pretty_json_bytes(bounded)) <= AMD_TEST_MATRIX_MAX_BYTES
    assert 0 < len(bounded["rows"]) < len(source["rows"])
    assert bounded["publication_retention"]["complete_relative_to_source"] is False

    report = _audit_substituted_matrix(bounded)

    assert not report.errors
    assert report.metrics["amd_matrix"]["details_complete"] is False
    assert report.metrics["amd_matrix"]["best_hardware"]["available"] is False


def test_matrix_audit_accepts_zero_retained_rows_only_with_valid_source_ledger():
    source, bounded = _production_shaped_compacted_matrix(max_bytes=35_000)

    assert source["rows"]
    assert bounded["rows"] == []
    assert bounded["publication_retention"]["matrix_rows"]["source"] == len(source["rows"])
    assert not _audit_substituted_matrix(bounded).errors

    bounded["publication_retention"]["matrix_rows"]["source"] = 0
    assert "matrix-publication-retention" in {
        finding.code for finding in _audit_substituted_matrix(bounded).errors
    }


@pytest.mark.parametrize(
    "tamper",
    (
        lambda payload: payload["publication_retention"]["matrix_rows"].__setitem__("published", 0),
        lambda payload: payload["summary"].__setitem__("passing_cells", payload["summary"]["passing_cells"] + 1),
        lambda payload: payload["summary"]["health_policies"]["best_hardware"].__setitem__("passing_groups", payload["summary"]["health_policies"]["best_hardware"]["passing_groups"] + 1),
        lambda payload: payload["rows"].reverse(),
        lambda payload: payload["publication_retention"]["logical_cohorts"].update({
            "source": payload["publication_retention"]["matrix_rows"]["source"] + 1,
            "omitted": (
                payload["publication_retention"]["matrix_rows"]["source"] + 1
                - payload["publication_retention"]["logical_cohorts"]["published"]
            ),
        }),
        lambda payload: payload["rows"][0]["cells"].__setitem__("unexpected", {}),
        lambda payload: payload["architectures"][1].__setitem__(
            "id", payload["architectures"][0]["id"]
        ),
    ),
)
def test_matrix_audit_rejects_tampered_partial_ledgers_and_source_aggregates(tamper):
    _, bounded = _production_shaped_compacted_matrix()
    tamper(bounded)

    assert _audit_substituted_matrix(bounded).errors


def test_dashboard_audit_covers_core_user_facing_data_files():
    covered = {spec.relpath for spec in DATA_SPECS}
    assert {
        "data/vllm/prs.json",
        "data/vllm/issues.json",
        "data/vllm/test_results.json",
        "data/vllm/ci/ci_health.json",
        "data/vllm/ci/dns_failures.json",
        "data/vllm/ci/docker_builds.json",
        "data/vllm/ci/analytics.json",
        "data/vllm/ci/amd_test_matrix.json",
        "data/vllm/ci/test_group_parity.json",
        "data/vllm/ci/queue_lifecycle.json",
        "data/vllm/ci/queue_timeseries.jsonl",
        "data/vllm/ci/workload_mapping.json",
        "data/vllm/ci/operations_v2.json",
        "data/vllm/ci/project_items.json",
        "data/vllm/ci/omni_surge_heuristic.json",
        "data/vllm/perf_eval/perf_eval.json",
    } <= covered


def _queue_lifecycle_audit_payload(now: datetime | None = None) -> dict:
    timestamp_coverage = {
        "scope": "current_api_query_before_ledger_merge",
        "jobs": 0,
        "with_runnable_at": 0,
        "with_started_at": 0,
        "with_finished_at": 0,
        "events_in_retention": {"incoming": 0, "served": 0, "completed": 0},
        "duration_samples_in_retention": {"queue_wait": 0, "runtime": 0},
    }
    return queue_lifecycle.build_summary(
        [],
        now=(now or datetime.now(timezone.utc)).replace(microsecond=0),
        collection={
            "complete": True,
            "query_start": "2026-08-01T00:00:00Z",
            "query_end_exclusive": "2026-08-01T01:00:00Z",
            "query_mode": "incremental_overlap",
            "queue_discovery": {"complete": True, "target_queue_count": 12},
            "source_coverage": {"complete": True},
            "unique_jobs": 0,
            "timestamp_coverage": timestamp_coverage,
        },
        previous_provenance={},
    )


@pytest.mark.parametrize(
    ("age_hours", "expected_stale"),
    (
        (17.9, False),
        (18.1, True),
    ),
)
def test_queue_lifecycle_staleness_matches_bounded_recovery_window(
    tmp_path, age_hours, expected_stale
):
    payload = _queue_lifecycle_audit_payload(
        datetime.now(timezone.utc) - timedelta(hours=age_hours)
    )
    output = tmp_path / "data" / "vllm" / "ci" / "queue_lifecycle.json"
    output.parent.mkdir(parents=True)
    output.write_text(json.dumps(payload))

    audit = DashboardAudit(tmp_path)
    audit.audit_queue_lifecycle()

    stale = "queue-lifecycle-stale" in {
        finding.code for finding in audit.report.warnings
    }
    assert stale is expected_stale


def test_queue_lifecycle_audit_validates_daily_wait_vector_counts(tmp_path):
    payload = _queue_lifecycle_audit_payload()
    output = tmp_path / "data" / "vllm" / "ci" / "queue_lifecycle.json"
    output.parent.mkdir(parents=True)
    output.write_text(json.dumps(payload))

    valid = DashboardAudit(tmp_path)
    valid.audit_queue_lifecycle()
    assert not {
        finding.code
        for finding in valid.report.errors
        if finding.code.startswith("queue-lifecycle-daily-waits")
    }

    payload["daily_wait_times"]["days"][0]["sample_count"] = 1
    output.write_text(json.dumps(payload))
    invalid = DashboardAudit(tmp_path)
    invalid.audit_queue_lifecycle()
    assert "queue-lifecycle-daily-waits-count" in {
        finding.code for finding in invalid.report.errors
    }

    payload = _queue_lifecycle_audit_payload()
    payload.pop("daily_wait_times")
    output.write_text(json.dumps(payload))
    missing = DashboardAudit(tmp_path)
    missing.audit_queue_lifecycle()
    assert "queue-lifecycle-daily-waits-shape" in {
        finding.code for finding in missing.report.errors
    }


def test_queue_lifecycle_audit_accepts_and_reconciles_bounded_daily_vectors(tmp_path):
    now = datetime(2026, 8, 11, 20, 0, tzinfo=timezone.utc)
    observation = {
        "schema_version": queue_lifecycle.SCHEMA_VERSION,
        "job_id": "a" * 64,
        "queue": queue_lifecycle.target_queues()[0],
        "timestamps": {
            "created_at": "2026-08-11T18:00:00Z",
            "runnable_at": "2026-08-11T18:10:00Z",
            "started_at": "2026-08-11T18:20:00Z",
            "finished_at": "2026-08-11T19:20:00Z",
        },
        "durations_seconds": {"queue_wait": 600.0, "runtime": 3_600.0},
        "outcome": "passed",
        "retry": {"retried": False, "is_retry": False, "retries_count": 0},
    }
    query_coverage = {
        "scope": "current_api_query_before_ledger_merge",
        "jobs": 1,
        "with_runnable_at": 1,
        "with_started_at": 1,
        "with_finished_at": 1,
        "events_in_retention": {"incoming": 1, "served": 1, "completed": 1},
        "duration_samples_in_retention": {"queue_wait": 1, "runtime": 1},
    }
    payload = queue_lifecycle.build_summary(
        [observation],
        now=now,
        collection={
            "complete": True,
            "query_start": "2026-08-04T00:00:00Z",
            "query_end_exclusive": "2026-08-11T20:00:00Z",
            "query_mode": queue_lifecycle.FULL_QUERY_MODE,
            "queue_discovery": {"complete": True, "target_queue_count": 12},
            "source_coverage": {"complete": True},
            "unique_jobs": 1,
            "timestamp_coverage": query_coverage,
        },
    )
    day = next(row for row in payload["daily_wait_times"]["days"] if row["sample_count"])
    waits = day["served_job_wait_seconds"]
    day.update(
        {
            "served_job_wait_seconds": [],
            "vector_complete": False,
            "published_sample_count": 0,
            "omitted_sample_count": len(waits),
            "distribution": queue_lifecycle._duration_summary(waits),
        }
    )
    payload["daily_wait_times"]["vector_coverage"] = {
        "complete": False,
        "observed_sample_count": 1,
        "published_sample_count": 0,
        "compacted_dates": [day["date"]],
        "method": "oldest_whole_day_vectors_replaced_by_exact_distribution_summary",
    }
    output = tmp_path / "data" / "vllm" / "ci" / "queue_lifecycle.json"
    output.parent.mkdir(parents=True)
    output.write_text(json.dumps(payload))

    valid = DashboardAudit(tmp_path)
    valid.audit_queue_lifecycle()
    assert not {
        finding.code
        for finding in valid.report.errors
        if finding.code.startswith("queue-lifecycle-daily-waits")
    }

    day["omitted_sample_count"] = 2
    output.write_text(json.dumps(payload))
    invalid = DashboardAudit(tmp_path)
    invalid.audit_queue_lifecycle()
    assert "queue-lifecycle-daily-waits-compaction" in {
        finding.code for finding in invalid.report.errors
    }


def test_queue_lifecycle_audit_reconciles_retained_and_query_scopes(tmp_path):
    payload = _queue_lifecycle_audit_payload()
    output = tmp_path / "data" / "vllm" / "ci" / "queue_lifecycle.json"
    output.parent.mkdir(parents=True)
    output.write_text(json.dumps(payload))

    valid = DashboardAudit(tmp_path)
    valid.audit_queue_lifecycle()
    assert not valid.report.errors

    cases = (
        ("coverage", "scope", "wrong", "queue-lifecycle-timestamp-scope"),
        ("coverage", "jobs", 1, "queue-lifecycle-timestamp-jobs"),
        ("query", "scope", "wrong", "queue-lifecycle-query-scope"),
        ("query", "jobs", 1, "queue-lifecycle-query-scope"),
    )
    for location, field, value, expected_code in cases:
        mutated = copy.deepcopy(payload)
        if location == "coverage":
            target = mutated["coverage"]["timestamp_fields"]
        else:
            target = mutated["provenance"]["collection"]["timestamp_coverage"]
        target[field] = value
        output.write_text(json.dumps(mutated))
        audit = DashboardAudit(tmp_path)
        audit.audit_queue_lifecycle()
        assert expected_code in {finding.code for finding in audit.report.errors}


def test_queue_lifecycle_audit_requires_exact_daily_retained_reconciliation(tmp_path):
    payload = _queue_lifecycle_audit_payload()
    day = payload["daily_wait_times"]["days"][0]
    day["served_job_wait_seconds"] = [1.0]
    day["sample_count"] = 1
    output = tmp_path / "data" / "vllm" / "ci" / "queue_lifecycle.json"
    output.parent.mkdir(parents=True)
    output.write_text(json.dumps(payload))

    audit = DashboardAudit(tmp_path)
    audit.audit_queue_lifecycle()

    assert "queue-lifecycle-daily-waits-coverage-reconciliation" in {
        finding.code for finding in audit.report.errors
    }


def test_queue_lifecycle_legacy_v1_is_bounded_fallback_not_producer_output(tmp_path):
    payload = _queue_lifecycle_audit_payload()
    retained = payload["coverage"]["timestamp_fields"]
    legacy_fields = {
        key: copy.deepcopy(value)
        for key, value in retained.items()
        if key not in {"scope", "duration_samples_in_retention"}
    }
    payload["coverage"]["timestamp_fields"] = legacy_fields
    payload["provenance"]["collection"]["timestamp_coverage"] = copy.deepcopy(
        legacy_fields
    )
    output = tmp_path / "data" / "vllm" / "ci" / "queue_lifecycle.json"
    output.parent.mkdir(parents=True)
    output.write_text(json.dumps(payload))

    fallback = DashboardAudit(tmp_path)
    fallback.audit_queue_lifecycle()
    assert not fallback.report.errors
    assert "queue-lifecycle-legacy-timestamp-coverage" in {
        finding.code for finding in fallback.report.warnings
    }

    producer = DashboardAudit(tmp_path)
    producer.audit_queue_lifecycle(require_current_scope=True)
    assert "queue-lifecycle-current-scope-required" in {
        finding.code for finding in producer.report.errors
    }

    day = payload["daily_wait_times"]["days"][0]
    day["served_job_wait_seconds"] = [1.0]
    day["sample_count"] = 1
    output.write_text(json.dumps(payload))
    incoherent = DashboardAudit(tmp_path)
    incoherent.audit_queue_lifecycle()
    assert "queue-lifecycle-daily-waits-total" in {
        finding.code for finding in incoherent.report.errors
    }


def test_queue_lifecycle_only_entrypoint_runs_without_site_packages(tmp_path):
    payload = _queue_lifecycle_audit_payload()
    output = tmp_path / "queue_lifecycle.json"
    output.write_text(json.dumps(payload))

    result = subprocess.run(
        [
            sys.executable,
            "-S",
            str(ROOT / "scripts" / "vllm" / "audit_dashboard_data.py"),
            "--queue-lifecycle-only",
            "--queue-lifecycle-path",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_queue_only_entrypoint_runs_targeted_semantic_audit(tmp_path, monkeypatch):
    queue_dir = tmp_path / "data" / "vllm" / "ci"
    queue_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    rows = []
    for minutes_ago in (10, 0):
        rows.append(
            {
                "ts": (now - timedelta(minutes=minutes_ago))
                .isoformat()
                .replace("+00:00", "Z"),
                "queues": {"amd_mi300_1": {"waiting": 1, "running": 0}},
                "total_waiting": 1,
                "total_running": 0,
                "sources": {"counts": "test-fixture"},
            }
        )
    (queue_dir / "queue_timeseries.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    (queue_dir / "queue_jobs.json").write_text(
        json.dumps({"ts": rows[-1]["ts"], "pending": [], "running": [],
                    "hardware_scope": "amd_mi_gpu",
                    "execution_scope_contract": operations_module.EXECUTION_SCOPE_CONTRACT})
    )
    queue_section_module.main(["--input-dir", str(queue_dir)])
    monkeypatch.setattr(audit_module, "ROOT", tmp_path)

    assert audit_module.main(["--queue-only", "--format", "json"]) == 0

    rows[-1]["total_waiting"] = 2
    (queue_dir / "queue_timeseries.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    assert audit_module.main(["--queue-only", "--format", "json"]) == 1


def test_queue_registry_fallback_staleness_and_drift_are_audit_warnings(tmp_path):
    fresh = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    healthy = DashboardAudit(tmp_path)
    healthy._audit_queue_registry({"registry": {"fetched_at": fresh}, "unregistered_active_queue_ids": ["amd_mi325_9"]})
    assert not healthy.report.warnings

    drifted = DashboardAudit(tmp_path)
    drifted._audit_queue_registry({
        "registry": {
            "fetched_at": "2026-01-01T00:00:00Z",
            "fallback": {"reason": "HTTPError: 404", "attempted_at": fresh},
            "unrecognized_queues": [{"device": "mi355_x", "queue": "amd-mi355-x"}],
        },
        "unregistered_active_queue_ids": ["amd_mi355_x_1"],
    })
    assert {finding.code for finding in drifted.report.warnings} == {
        "amd-queue-registry-fallback",
        "amd-queue-registry-stale",
        "amd-queue-registry-unrecognized",
        "amd-queue-unregistered-active",
    }


def test_queue_producer_accepts_first_idle_snapshot_and_checks_derived_files(
    tmp_path,
):
    queue_dir = tmp_path / "data" / "vllm" / "ci"
    queue_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    snapshot = {
        "ts": now.isoformat().replace("+00:00", "Z"),
        "queues": {"amd_mi300_1": {"waiting": 0, "running": 0}},
        "total_waiting": 0,
        "total_running": 0,
        "sources": {"counts": "test-fixture"},
    }
    (queue_dir / "queue_timeseries.jsonl").write_text(json.dumps(snapshot) + "\n")
    (queue_dir / "queue_jobs.json").write_text(
        json.dumps({"ts": snapshot["ts"], "pending": [], "running": []})
    )
    queue_section_module.main(["--input-dir", str(queue_dir)])

    valid = DashboardAudit(tmp_path)
    valid.audit_queue_data(validate_derived=True)
    assert not valid.report.errors
    assert {finding.code for finding in valid.report.warnings} == {
        "queue-history-bootstrap"
    }

    chart_path = queue_dir / "queue_history_chart.json"
    original_chart = chart_path.read_text()
    chart_path.write_text('{"schema_version":1,"points":[]}\n')
    corrupt_chart = DashboardAudit(tmp_path)
    corrupt_chart.audit_queue_data(validate_derived=True)
    assert "queue-history-chart-projection" in {
        finding.code for finding in corrupt_chart.report.errors
    }

    chart_path.write_text(original_chart)
    (queue_dir / "operations_v2" / "queue.json").write_text('{"queue":{}}\n')
    corrupt_section = DashboardAudit(tmp_path)
    corrupt_section.audit_queue_data(validate_derived=True)
    assert "queue-section-projection" in {
        finding.code for finding in corrupt_section.report.errors
    }

    (queue_dir / "operations_v2" / "queue.json").write_text(
        json.dumps(queue_section_module.build_queue_section(queue_dir)) + "\n"
    )
    jobs = json.loads((queue_dir / "queue_jobs.json").read_text())
    jobs["ts"] = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    (queue_dir / "queue_jobs.json").write_text(json.dumps(jobs))
    queue_section_module.main(["--input-dir", str(queue_dir)])
    mixed_generation = DashboardAudit(tmp_path)
    mixed_generation.audit_queue_data(validate_derived=True)
    assert "queue-jobs-detail-status" in {
        finding.code for finding in mixed_generation.report.errors
    }


def test_queue_only_audit_enforces_exact_operations_section_cap(tmp_path):
    queue_dir = tmp_path / "data" / "vllm" / "ci"
    queue_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    snapshot = {
        "ts": now.isoformat().replace("+00:00", "Z"),
        "queues": {"amd_mi300_1": {"waiting": 0, "running": 0}},
        "total_waiting": 0,
        "total_running": 0,
        "sources": {"counts": "test-fixture"},
    }
    (queue_dir / "queue_timeseries.jsonl").write_text(json.dumps(snapshot) + "\n")
    (queue_dir / "queue_jobs.json").write_text(
        json.dumps({"ts": snapshot["ts"], "pending": [], "running": []})
    )
    queue_section_module.main(["--input-dir", str(queue_dir)])
    section_path = queue_dir / "operations_v2" / "queue.json"
    section_path.write_bytes(
        section_path.read_bytes().rstrip()
        + b" " * queue_section_module.QUEUE_SECTION_MAX_BYTES
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_queue_data(validate_derived=True)

    assert "operations-queue-payload-budget" in {
        finding.code for finding in audit.report.errors
    }


def test_current_queue_reprojection_migrates_legacy_targeted_state(tmp_path):
    queue_dir = tmp_path / "data" / "vllm" / "ci"
    operations_dir = queue_dir / "operations_v2"
    operations_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    observed_at = now.isoformat().replace("+00:00", "Z")
    snapshot = {
        "ts": observed_at,
        "queues": {"amd_mi300_1": {"waiting": 1, "running": 2}},
        "total_waiting": 1,
        "total_running": 2,
        "sources": {"counts": "legacy-durable-queue"},
    }
    jobs = {"ts": observed_at, "pending": [], "running": []}
    history_bytes = (json.dumps(snapshot) + "\n").encode()
    jobs_bytes = (json.dumps(jobs) + "\n").encode()
    (queue_dir / "queue_timeseries.jsonl").write_bytes(history_bytes)
    (queue_dir / "queue_jobs.json").write_bytes(jobs_bytes)
    # Reproduce a durable branch generated before the exact queue-section cap
    # and compact chart contracts existed.
    (operations_dir / "queue.json").write_text(
        json.dumps({"queue": {"snapshot": snapshot, "queue_jobs": jobs}}) + "\n"
    )
    (queue_dir / "queue_history_chart.json").write_text(
        '{"schema_version":1,"points":[]}\n'
    )

    legacy = DashboardAudit(tmp_path)
    legacy.audit_queue_data(validate_derived=True)
    assert {
        "operations-queue-payload-budget",
        "queue-section-projection",
        "queue-history-chart-projection",
    } <= {finding.code for finding in legacy.report.errors}

    queue_section_module.main(["--input-dir", str(queue_dir)])

    assert (queue_dir / "queue_timeseries.jsonl").read_bytes() == history_bytes
    assert (queue_dir / "queue_jobs.json").read_bytes() == jobs_bytes
    migrated = DashboardAudit(tmp_path)
    migrated.audit_queue_data(validate_derived=True)
    assert not migrated.report.errors
    projected = json.loads((operations_dir / "queue.json").read_text())
    assert projected["queue"]["operations_publication_retention"]["max_bytes"] == (
        queue_section_module.QUEUE_SECTION_MAX_BYTES
    )


def test_queue_audit_accepts_current_metrics_with_an_explicit_retained_overlay(tmp_path):
    queue_dir = tmp_path / "data" / "vllm" / "ci"
    queue_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    metrics_at = now.isoformat().replace("+00:00", "Z")
    details_at = (now - timedelta(minutes=40)).isoformat().replace("+00:00", "Z")
    snapshot = {
        "ts": metrics_at,
        "metrics_observed_at": metrics_at,
        "details_observed_at": details_at,
        "details_status": "retained_not_refreshed",
        "details_refresh_attempted_at": None,
        "queues": {"amd_mi300_1": {"waiting": 0, "running": 0}},
        "total_waiting": 0,
        "total_running": 0,
        "sources": {"counts": "cluster_metrics"},
        "request_telemetry": {
            "metrics_request_starts": 1,
            "details_request_starts": 0,
            "total_request_starts": 1,
            "metrics_request_limit": 2,
            "details_request_limit": 0,
        },
    }
    jobs = {
        "schema_version": 2,
        "ts": details_at,
        "metrics_observed_at": metrics_at,
        "details_observed_at": details_at,
        "details_status": "retained_not_refreshed",
        "details_refresh_attempted_at": None,
        "details_request_page_cap": None,
        "zombie_threshold_min": 240,
        "pending": [],
        "running": [],
    }
    (queue_dir / "queue_timeseries.jsonl").write_text(json.dumps(snapshot) + "\n")
    (queue_dir / "queue_jobs.json").write_text(json.dumps(jobs))
    queue_section_module.main(["--input-dir", str(queue_dir)])

    audit = DashboardAudit(tmp_path)
    audit.audit_queue_data(validate_derived=True)
    assert not audit.report.errors


def _dns_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def _dns_audit_payload(now: datetime | None = None) -> dict:
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    retention_start = now - timedelta(hours=720)
    first_at = now - timedelta(minutes=30)
    job_id = "00000000-0000-4000-8000-000000000001"
    option_hours = {
        "1h": 1,
        "3h": 3,
        "12h": 12,
        "24h": 24,
        "72h": 72,
        "168h": 168,
        "720h": 720,
    }
    coverage = {
        "status": "complete",
        "complete": True,
        "discovery_complete": True,
        "eligible_jobs": 1,
        "scanned_jobs": 1,
        "positive_jobs": 1,
        "negative_jobs": 0,
        "pending_jobs": 0,
        "unavailable_jobs": 0,
        "oversize_jobs": 0,
    }
    row = {
        "queue": "amd_mi300_1",
        "node": "node-1",
        "hardware": "MI300",
        "affected_jobs": 1,
        "passed_jobs": 0,
        "soft_failed_jobs": 0,
        "hard_failed_jobs": 1,
        "episodes": 1,
        "huggingface_affected_jobs": 1,
        "evidence_total": 1,
    }
    windows = {}
    for window_id, hours in option_hours.items():
        windows[window_id] = {
            "start": _dns_iso(now - timedelta(hours=hours)),
            "end_exclusive": _dns_iso(now),
            "coverage": copy.deepcopy(coverage),
            "totals": {
                "affected_jobs": 1,
                "passed_jobs": 0,
                "soft_failed_jobs": 0,
                "hard_failed_jobs": 1,
                "episodes": 1,
                "huggingface_affected_jobs": 1,
                "queues": 1,
                "nodes": 1,
                "evidence_total": 1,
            },
            "rows": [copy.deepcopy(row)],
        }
    return {
        "schema_version": 1,
        "outcome_contract": "dns-job-outcomes-v1",
        "generated_at": _dns_iso(now),
        "retention": {
            "start": _dns_iso(retention_start),
            "end_exclusive": _dns_iso(now),
            "hours": 720,
        },
        "default_window": "24h",
        "window_options": [
            {"id": "1h", "label": "Last hour", "hours": 1},
            {"id": "3h", "label": "Last 3 hours", "hours": 3},
            {"id": "12h", "label": "Last 12 hours", "hours": 12},
            {"id": "24h", "label": "Last day", "hours": 24},
            {"id": "72h", "label": "Last 3 days", "hours": 72},
            {"id": "168h", "label": "Last 7 days", "hours": 168},
            {"id": "720h", "label": "Last 30 days", "hours": 720},
        ],
        "count_basis": "distinct_buildkite_job_attempts_with_strong_dns_evidence",
        "scope": {
            "organization": "vllm",
            "pipelines": ["ci"],
            "branches": "all",
            "job_types": ["script"],
            "states": ["soft", "hard"],
            "queue_scope": "active_amd_gpu",
            "hardware_scope": "amd_mi_gpu",
            "retried_jobs": "included",
        },
        "classifier": {
            "id": "dns-v1",
            "episode_gap_seconds": 5,
            "max_log_bytes": 16777216,
            "target_categories": [
                "huggingface_hub",
                "vllm_public_assets",
                "aws_s3",
                "github",
                "pypi",
                "other_public",
                "unknown",
            ],
        },
        "coverage": {
            **coverage,
            "discovery_start": _dns_iso(retention_start),
            "discovery_end_exclusive": _dns_iso(now),
        },
        "windows": windows,
        "evidence": {
            "evidence_total": 1,
            "shown": 1,
            "truncated": False,
            "items": [
                {
                    "id": hashlib.sha256(
                        f"dns-evidence-v1\0ci\0{job_id}".encode()
                    ).hexdigest(),
                    "first_at": _dns_iso(first_at),
                    "last_at": _dns_iso(first_at),
                    "time_basis": "log_timestamp",
                    "pipeline": "ci",
                    "queue": "amd_mi300_1",
                    "node": "node-1",
                    "hardware": "MI300",
                    "build_number": 123,
                    "job_id": job_id,
                    "state": "hard",
                    "episodes": 1,
                    "match_count": 1,
                    "signature_ids": ["temporary_name_resolution"],
                    "target_categories": ["huggingface_hub"],
                    "window_ids": list(option_hours),
                    "window_metrics": {
                        window_id: {
                            "first_at": _dns_iso(first_at),
                            "last_at": _dns_iso(first_at),
                            "episodes": 1,
                            "match_count": 1,
                            "signature_ids": ["temporary_name_resolution"],
                            "target_categories": ["huggingface_hub"],
                        }
                        for window_id in option_hours
                    },
                }
            ],
        },
    }


def _dns_not_collected_payload(now: datetime | None = None) -> dict:
    """Build an isolated structural seed without reading mutable repo data."""
    payload = _dns_audit_payload(now)
    zero_coverage = {
        "status": "not_collected",
        "complete": False,
        "discovery_complete": False,
        "eligible_jobs": 0,
        "scanned_jobs": 0,
        "positive_jobs": 0,
        "negative_jobs": 0,
        "pending_jobs": 0,
        "unavailable_jobs": 0,
        "oversize_jobs": 0,
    }
    payload["coverage"].update(zero_coverage)
    for block in payload["windows"].values():
        block["coverage"] = copy.deepcopy(zero_coverage)
        block["totals"] = {key: 0 for key in block["totals"]}
        block["rows"] = []
    payload["evidence"] = {
        "evidence_total": 0,
        "shown": 0,
        "truncated": False,
        "items": [],
    }
    return payload


def _write_dns_audit_payload(root: Path, payload: dict) -> Path:
    path = root / "data/vllm/ci/dns_failures.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def test_dns_audit_accepts_a_reconciled_complete_payload(tmp_path):
    _write_dns_audit_payload(tmp_path, _dns_audit_payload())
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert audit.report.errors == []
    assert audit.report.degradations == []
    assert audit.report.metrics["dns_health"]["coverage_status"] == "complete"
    assert audit.report.metrics["dns_health"]["outcome_breakdown_complete"] is True


def test_dns_only_entrypoint_runs_without_site_packages(tmp_path):
    payload_path = _write_dns_audit_payload(tmp_path, _dns_audit_payload())

    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            str(Path(audit_module.__file__).resolve()),
            "--dns-only",
            "--dns-path",
            str(payload_path),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "Errors: 0" in completed.stdout


def _write_docker_builds_payload(root: Path, generated_at: datetime) -> Path:
    from vllm.ci import docker_builds

    window_from = generated_at - timedelta(days=docker_builds.RETENTION_DAYS)
    row = docker_builds.JobRow(
        id="0193a3b2-58c1-4f4e-9d1e-2f2b6b7c8d9e",
        build=1234,
        pipeline="ci",
        step="image-build-amd",
        state="passed",
        source="main",
        retried=False,
        created_at=generated_at.replace(microsecond=0) - timedelta(hours=1),
        wait_s=4,
        run_s=840,
        exit=0,
    )
    payload = docker_builds.encode_public(
        [row],
        generated_at=generated_at,
        window_days=docker_builds.RETENTION_DAYS,
        coverage=docker_builds.complete_coverage(window_from.replace(microsecond=0)),
    )
    path = root / docker_builds.PUBLIC_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, separators=(",", ":")))
    return path


def _docker_builds_codes(root: Path) -> dict[str, set[str]]:
    audit = DashboardAudit(root)
    audit.audit_docker_builds()
    return {
        "errors": {finding.code for finding in audit.report.errors},
        "degradations": {finding.code for finding in audit.report.degradations},
    }


def _write_docker_builds_seed(root: Path) -> None:
    from vllm.ci import docker_builds

    path = root / docker_builds.PUBLIC_PATH
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(docker_builds.seed_payload(datetime.now(timezone.utc))))


def _docker_bootstrap_evidence(
    root: Path, monkeypatch, *, state: str, attempts: int = 5, age=timedelta(0),
) -> None:
    from vllm import docker_builds_bootstrap

    path = root / "docker-builds-bootstrap.json"
    path.write_text(json.dumps({
        "schema_version": 1,
        "observed_at": (datetime.now(timezone.utc) - age).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "state": state,
        "attempts": attempts,
        "max_attempts": 16,
        "run_id": "41005079244",
    }))
    monkeypatch.setenv(docker_builds_bootstrap.EVIDENCE_ENV, str(path))


def _docker_seed_findings(root: Path) -> dict[str, set[str]]:
    audit = DashboardAudit(root)
    audit.audit_docker_builds()
    return {
        "degradations": {finding.code for finding in audit.report.degradations},
        "warnings": {finding.code for finding in audit.report.warnings},
    }


def test_docker_builds_seed_is_degradation_not_error(tmp_path, monkeypatch):
    monkeypatch.delenv("DOCKER_BUILDS_BOOTSTRAP_EVIDENCE", raising=False)
    _write_docker_builds_seed(tmp_path)

    assert _docker_builds_codes(tmp_path) == {
        "errors": set(),
        "degradations": {"docker-builds-not-collected"},
    }


def test_docker_builds_resumable_bootstrap_is_pending_not_degraded(tmp_path, monkeypatch):
    _write_docker_builds_seed(tmp_path)
    _docker_bootstrap_evidence(tmp_path, monkeypatch, state="pending")

    assert _docker_seed_findings(tmp_path) == {
        "degradations": set(),
        "warnings": {"docker-builds-bootstrap-pending"},
    }


@pytest.mark.parametrize(
    "evidence",
    [
        {"state": "pending", "attempts": 16},
        {"state": "over-budget", "attempts": 16},
        {"state": "failed"},
        {"state": "unknown"},
        {"state": "pending", "age": timedelta(hours=3)},
    ],
    ids=["at-budget", "over-budget", "failed-run", "unknown", "stale-evidence"],
)
def test_docker_builds_bootstrap_outside_its_bound_stays_degraded(
    tmp_path, monkeypatch, evidence,
):
    _write_docker_builds_seed(tmp_path)
    _docker_bootstrap_evidence(tmp_path, monkeypatch, **evidence)

    assert _docker_seed_findings(tmp_path) == {
        "degradations": {"docker-builds-not-collected"},
        "warnings": set(),
    }


def test_docker_builds_stale_after_6h(tmp_path):
    now = datetime.now(timezone.utc)
    _write_docker_builds_payload(tmp_path, now - timedelta(hours=1))
    assert _docker_builds_codes(tmp_path) == {"errors": set(), "degradations": set()}

    _write_docker_builds_payload(tmp_path, now - timedelta(hours=7))
    assert _docker_builds_codes(tmp_path) == {
        "errors": set(),
        "degradations": {"docker-builds-stale"},
    }


def test_docker_builds_url_is_error(tmp_path, monkeypatch, capsys):
    path = _write_docker_builds_payload(tmp_path, datetime.now(timezone.utc))
    payload = json.loads(path.read_text())
    payload["jobs"]["id"][0] = "https://buildkite.com/vllm/ci/builds/1234"
    path.write_text(json.dumps(payload))

    codes = _docker_builds_codes(tmp_path)
    assert {"docker-builds-secret-or-url", "docker-builds-schema"} <= codes["errors"]

    monkeypatch.setattr(audit_module, "ROOT", tmp_path)
    assert audit_module.main([
        "--docker-builds-only", "--docker-builds-path", str(path), "--format", "json",
    ]) == 1
    capsys.readouterr()


def _dns_candidate_with_changed_lifecycle(tmp_path):
    """Model the full workflow importing lifecycle before validating DNS."""
    now = datetime.now(timezone.utc)
    dns_path = _write_dns_audit_payload(
        tmp_path, _dns_audit_payload(now - timedelta(hours=13)),
    )
    lifecycle = tmp_path / "data/vllm/ci/queue_lifecycle.json"
    lifecycle.write_text('{"generation":"previous"}\n')
    entries = {
        "dns_health": {"data/vllm/ci/dns_failures.json": _manifest_descriptor(dns_path)},
        "queue_lifecycle": {"data/vllm/ci/queue_lifecycle.json": _manifest_descriptor(lifecycle)},
    }
    clock = _dns_iso(now)
    state_path = _write_publication_state(tmp_path, {
        "schema_version": 2,
        "surface_contract_version": audit_module.SURFACE_CONTRACT_VERSION,
        "generated_at": clock,
        "baseline_ref": "0" * 40,
        "mode": "fallback",
        "degraded_surfaces": sorted(entries),
        "fresh_degraded_surfaces": [],
        "fallback_surfaces": sorted(entries),
        "degraded_since": {surface: clock for surface in entries},
        "fallback_since": {surface: clock for surface in entries},
        "fallback_max_age_hours": 36,
        "restored_manifest": entries,
        "restored_paths": {surface: sorted(paths) for surface, paths in entries.items()},
    })
    lifecycle.write_text('{"generation":"new independently validated candidate"}\n')
    return dns_path, lifecycle, state_path


def test_external_dns_candidate_keeps_stale_source_local_and_rejects_it(
    tmp_path, monkeypatch, capsys,
):
    dns_path, _lifecycle, _state_path = _dns_candidate_with_changed_lifecycle(tmp_path)
    monkeypatch.setattr(audit_module, "ROOT", tmp_path)

    assert audit_module.main(["--dns-only", "--dns-path", str(dns_path), "--format", "json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] == []
    assert [finding["code"] for finding in report["degradations"]] == ["dns-health-stale"]
    assert "publication-fallback-manifest-mismatch" not in {
        finding["code"] for finding in report["errors"]
    }


def test_external_dns_candidate_does_not_borrow_a_valid_baseline_age_waiver(
    tmp_path, monkeypatch, capsys,
):
    dns_path, lifecycle, _state_path = _dns_candidate_with_changed_lifecycle(tmp_path)
    lifecycle.write_text('{"generation":"previous"}\n')
    monkeypatch.setattr(audit_module, "ROOT", tmp_path)

    assert audit_module.main(["--dns-only", "--format", "json"]) == 0
    canonical = json.loads(capsys.readouterr().out)
    assert canonical["errors"] == [] and canonical["degradations"] == []
    assert "dns-health-stale-fallback" in {finding["code"] for finding in canonical["warnings"]}

    assert audit_module.main(["--dns-only", "--dns-path", str(dns_path), "--format", "json"]) == 1
    candidate = json.loads(capsys.readouterr().out)
    assert [finding["code"] for finding in candidate["degradations"]] == ["dns-health-stale"]
    assert "dns-health-stale-fallback" not in {finding["code"] for finding in candidate["warnings"]}


def test_external_dns_candidate_accepts_fresh_data_and_still_checks_its_schema(
    tmp_path, monkeypatch, capsys,
):
    dns_path, _lifecycle, _state_path = _dns_candidate_with_changed_lifecycle(tmp_path)
    monkeypatch.setattr(audit_module, "ROOT", tmp_path)
    fresh = _dns_audit_payload()
    dns_path.write_text(json.dumps(fresh))

    assert audit_module.main(["--dns-only", "--dns-path", str(dns_path), "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] == [] and report["degradations"] == []

    fresh["schema_version"] = 999
    dns_path.write_text(json.dumps(fresh))
    assert audit_module.main(["--dns-only", "--dns-path", str(dns_path), "--format", "json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "dns-health-schema-version" in {finding["code"] for finding in report["errors"]}


def test_default_and_full_audits_still_verify_lifecycle_fallback_hashes(
    tmp_path, monkeypatch, capsys,
):
    _dns_path, _lifecycle, _state_path = _dns_candidate_with_changed_lifecycle(tmp_path)
    monkeypatch.setattr(audit_module, "ROOT", tmp_path)
    assert audit_module.main(["--dns-only", "--format", "json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "publication-fallback-manifest-mismatch" in {
        finding["code"] for finding in report["errors"]
    }
    full = DashboardAudit(tmp_path).run()
    assert "publication-fallback-manifest-mismatch" in {
        finding.code for finding in full.errors
    }


def test_dns_audit_accepts_legacy_payload_with_outcome_warning(tmp_path):
    payload = _dns_audit_payload()
    payload.pop("outcome_contract")
    outcome_fields = {
        "passed_jobs",
        "soft_failed_jobs",
        "hard_failed_jobs",
    }
    for block in payload["windows"].values():
        for field in outcome_fields:
            block["totals"].pop(field)
        for row in block["rows"]:
            for field in outcome_fields:
                row.pop(field)
    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert audit.report.errors == []
    assert {finding.code for finding in audit.report.warnings} == {
        "dns-health-outcome-contract-legacy"
    }
    assert audit.report.metrics["dns_health"]["outcome_breakdown_complete"] is False


@pytest.mark.parametrize(("offset", "accepted"), [(-1, True), (1, False)])
def test_dns_audit_accepts_all_states_scope_only_before_its_retirement(tmp_path, offset, accepted):
    payload = _dns_audit_payload(
        audit_module.DNS_ALL_STATES_SCOPE_RETIRED_AT + timedelta(hours=offset)
    )
    payload["scope"]["states"] = ["passed", "soft", "hard"]
    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert ("dns-health-scope" in {finding.code for finding in audit.report.errors}) is not accepted


def test_dns_audit_rejects_unreconciled_outcome_breakdown(tmp_path):
    payload = _dns_audit_payload()
    payload["windows"]["1h"]["totals"]["hard_failed_jobs"] = 0
    payload["windows"]["1h"]["rows"][0]["hard_failed_jobs"] = 0
    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert "dns-health-outcome-reconciliation" in {
        finding.code for finding in audit.report.errors
    }


def test_dns_audit_keeps_honest_partial_coverage_as_a_local_warning(tmp_path):
    payload = _dns_audit_payload()
    now = datetime.fromisoformat(payload["generated_at"].replace("Z", "+00:00"))
    discovery_start = now - timedelta(hours=24)
    payload["coverage"].update(
        {
            "status": "partial",
            "complete": False,
            "discovery_complete": False,
            "discovery_start": _dns_iso(discovery_start),
        }
    )
    for option in payload["window_options"]:
        coverage = payload["windows"][option["id"]]["coverage"]
        complete = option["hours"] <= 24
        coverage.update(
            {
                "status": "complete" if complete else "partial",
                "complete": complete,
                "discovery_complete": complete,
            }
        )

    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert audit.report.errors == []
    assert audit.report.degradations == []
    assert [finding.code for finding in audit.report.warnings] == [
        "dns-health-partial"
    ]
    assert audit.report.metrics["dns_health"]["coverage_status"] == "partial"


def test_dns_audit_accepts_fixed_getaddrinfo_signature_enums(tmp_path):
    payload = _dns_audit_payload()
    item = payload["evidence"]["items"][0]
    item["signature_ids"] = ["getaddrinfo_eai_again", "getaddrinfo_failed"]
    for metric in item["window_metrics"].values():
        metric["signature_ids"] = ["getaddrinfo_eai_again", "getaddrinfo_failed"]
    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert audit.report.errors == []


def test_dns_audit_rejects_selected_window_evidence_metric_drift(tmp_path):
    payload = _dns_audit_payload()
    metric = payload["evidence"]["items"][0]["window_metrics"]["1h"]
    metric["episodes"] = 2
    metric["match_count"] = 2
    metric["target_categories"] = ["github"]
    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert "dns-health-evidence-reconciliation" in {
        finding.code for finding in audit.report.errors
    }


def test_dns_audit_rejects_out_of_order_window_metrics(tmp_path):
    payload = _dns_audit_payload()
    item = payload["evidence"]["items"][0]
    item["window_metrics"] = dict(reversed(item["window_metrics"].items()))
    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert "dns-health-evidence-window" in {
        finding.code for finding in audit.report.errors
    }


def test_dns_audit_accepts_the_backend_public_projection(tmp_path):
    from vllm.ci.dns_failures import (
        DnsClassification,
        build_public_output,
        empty_state,
        iso_timestamp,
        scan_record,
        write_public_output,
    )

    now = datetime.now(timezone.utc).replace(microsecond=0)
    state = empty_state(now, now - timedelta(hours=720))
    observed_at = iso_timestamp(now - timedelta(minutes=15))
    state["jobs"] = [
        scan_record(
            {
                "pipeline": "amd-ci",
                "build_number": 456,
                "job_id": "00000000-0000-4000-8000-000000000002",
                "queue": "amd_mi300_1",
                "node": "node-2",
                "hardware": "MI300",
                "state": "passed",
                "started_at": iso_timestamp(now - timedelta(minutes=30)),
                "finished_at": iso_timestamp(now - timedelta(minutes=10)),
            },
            DnsClassification(
                match_count=1,
                episode_times=(observed_at,),
                signature_ids=("temporary_name_resolution",),
                target_categories=("huggingface_hub",),
                time_basis="log_timestamp",
            ),
            attempted_at=iso_timestamp(now),
        )
    ]
    path = tmp_path / "data/vllm/ci/dns_failures.json"
    write_public_output(path, build_public_output(state))
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert audit.report.errors == []
    assert audit.report.degradations == []


def test_dns_writer_compaction_passes_the_dns_only_cli(tmp_path, monkeypatch):
    from vllm.ci import dns_failures as dns_backend

    output = _dns_audit_payload()
    path = tmp_path / "dns_failures.json"
    monkeypatch.setattr(dns_backend, "PUBLIC_OUTPUT_MAX_BYTES", 8_000)
    dns_backend.write_public_output(path, output)

    written = json.loads(path.read_text(encoding="utf-8"))
    retention = written["publication_retention"]
    assert path.stat().st_size <= 8_000
    assert retention["complete_relative_to_source"] is False
    assert retention["window_rows"]["720h"] == {
        "source": 1,
        "published": 0,
        "omitted": 1,
        "complete": False,
    }
    assert written["windows"]["720h"]["totals"]["affected_jobs"] == 1

    completed = subprocess.run(
        [
            sys.executable,
            "-S",
            str(Path(audit_module.__file__).resolve()),
            "--dns-only",
            "--dns-path",
            str(path),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "Errors: 0" in completed.stdout


def test_dns_audit_accepts_legacy_writer_bound_only_when_file_fits_current_budget(
    tmp_path,
):
    from vllm.ci import dns_failures as dns_backend

    path = tmp_path / "data/vllm/ci/dns_failures.json"
    dns_backend.write_public_output(path, _dns_audit_payload())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["publication_retention"]["max_bytes"] = (
        dns_backend.LEGACY_PUBLIC_OUTPUT_MAX_BYTES
    )
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert path.stat().st_size <= dns_backend.PUBLIC_OUTPUT_MAX_BYTES

    audit = DashboardAudit(tmp_path)
    audit.audit_dns_failures()

    assert audit.report.errors == []


def test_dns_audit_rejects_mismatched_publication_retention(tmp_path):
    from vllm.ci import dns_failures as dns_backend

    path = tmp_path / "data/vllm/ci/dns_failures.json"
    dns_backend.write_public_output(path, _dns_audit_payload())
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["publication_retention"]["window_rows"]["1h"]["published"] += 1
    path.write_text(json.dumps(payload), encoding="utf-8")

    audit = DashboardAudit(tmp_path)
    audit.audit_dns_failures()

    assert "dns-health-publication-retention" in {
        finding.code for finding in audit.report.errors
    }


def test_dns_audit_rejects_impossible_retained_source_row_count(tmp_path):
    from vllm.ci import dns_failures as dns_backend

    path = tmp_path / "data/vllm/ci/dns_failures.json"
    dns_backend.write_public_output(path, _dns_audit_payload())
    payload = json.loads(path.read_text(encoding="utf-8"))
    counts = payload["publication_retention"]["window_rows"]["1h"]
    counts["source"] = payload["windows"]["1h"]["totals"]["affected_jobs"] + 1
    counts["omitted"] = counts["source"] - counts["published"]
    counts["complete"] = False
    payload["publication_retention"]["complete_relative_to_source"] = False
    path.write_text(json.dumps(payload), encoding="utf-8")

    audit = DashboardAudit(tmp_path)
    audit.audit_dns_failures()

    assert any(
        finding.code == "dns-health-publication-retention"
        and "source cannot reconcile" in finding.message
        for finding in audit.report.errors
    )


def test_dns_audit_rejects_impossible_retained_source_evidence_count(tmp_path):
    from vllm.ci import dns_failures as dns_backend

    path = tmp_path / "data/vllm/ci/dns_failures.json"
    dns_backend.write_public_output(path, _dns_audit_payload())
    payload = json.loads(path.read_text(encoding="utf-8"))
    counts = payload["publication_retention"]["evidence"]
    counts["source"] = payload["evidence"]["evidence_total"] + 1
    counts["omitted"] = counts["source"] - counts["published"]
    counts["complete"] = False
    payload["publication_retention"]["complete_relative_to_source"] = False
    path.write_text(json.dumps(payload), encoding="utf-8")

    audit = DashboardAudit(tmp_path)
    audit.audit_dns_failures()

    assert any(
        finding.code == "dns-health-publication-retention"
        and "source cannot exceed" in finding.message
        for finding in audit.report.errors
    )


def test_dns_backend_window_coverage_tracks_window_relative_positives(tmp_path):
    from vllm.ci.dns_failures import (
        DnsClassification,
        build_public_output,
        empty_state,
        iso_timestamp,
        scan_record,
    )

    now = datetime.now(timezone.utc).replace(microsecond=0)
    state = empty_state(now, now - timedelta(hours=720))
    state["scoped_discovery"] = {
        "version": 1,
        "hardware_scope": "amd_mi_gpu",
        "pipelines": ["ci"],
        "start": iso_timestamp(now - timedelta(hours=720)),
        "end_exclusive": iso_timestamp(now),
        "complete": True,
    }
    state["jobs"] = [
        scan_record(
            {
                "pipeline": "ci",
                "build_number": 457,
                "job_id": "00000000-0000-4000-8000-000000000003",
                "queue": "amd_mi300_1",
                "node": "node-3",
                "hardware": "MI300",
                "state": "hard",
                "started_at": iso_timestamp(now - timedelta(hours=3)),
                "finished_at": iso_timestamp(now - timedelta(minutes=10)),
                "execution_proof": {
                    "version": 2,
                    "source_commit": "a" * 40,
                    "definition_tree": "b" * 40,
                    "classification": "amd_mi_gpu",
                },
            },
            DnsClassification(
                match_count=1,
                episode_times=(iso_timestamp(now - timedelta(hours=2)),),
                signature_ids=("temporary_name_resolution",),
                target_categories=("huggingface_hub",),
                time_basis="log_timestamp",
            ),
            attempted_at=iso_timestamp(now),
        )
    ]
    payload = build_public_output(state)
    assert payload["windows"]["1h"]["coverage"]["positive_jobs"] == 0
    assert payload["windows"]["1h"]["coverage"]["negative_jobs"] == 1
    assert payload["windows"]["1h"]["totals"]["affected_jobs"] == 0
    assert payload["windows"]["24h"]["coverage"]["positive_jobs"] == 1
    assert payload["windows"]["24h"]["totals"]["affected_jobs"] == 1
    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert audit.report.errors == []


def test_dns_audit_accepts_the_structural_seed_as_fresh_degradation(tmp_path):
    _write_dns_audit_payload(tmp_path, _dns_not_collected_payload())
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert audit.report.errors == []
    assert {finding.code for finding in audit.report.degradations} == {
        "dns-health-not-collected"
    }


def test_dns_audit_rejects_sensitive_unknown_and_unreconciled_data(tmp_path):
    payload = _dns_audit_payload()
    payload["unexpected"] = "private"
    payload["evidence"]["items"][0]["job_name"] = "xoxb-" + "1" * 32
    payload["evidence"]["items"][0]["job_id"] = (
        "00000000-0000-4000-8000-00000000000A"
    )
    payload["windows"]["1h"]["totals"]["episodes"] = 2
    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    codes = {finding.code for finding in audit.report.errors}
    assert {
        "dns-health-schema",
        "dns-health-sensitive-content",
        "dns-health-job-id",
        "dns-health-window-reconciliation",
    } <= codes


def test_dns_audit_tolerates_scheduler_delay_inside_twelve_hour_window(tmp_path):
    recent = _dns_audit_payload(datetime.now(timezone.utc) - timedelta(hours=11))
    _write_dns_audit_payload(tmp_path, recent)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert audit_module.DNS_MAX_FRESH_AGE_HOURS == 12
    assert "dns-health-stale" not in {
        finding.code for finding in audit.report.degradations
    }


def test_dns_audit_rejects_false_complete_and_degrades_stale_partial_data(tmp_path):
    stale = _dns_audit_payload(datetime.now(timezone.utc) - timedelta(hours=13))
    coverage_blocks = [stale["coverage"]] + [
        window["coverage"] for window in stale["windows"].values()
    ]
    for coverage in coverage_blocks:
        coverage.update(
            status="partial",
            complete=False,
            eligible_jobs=2,
            pending_jobs=1,
        )
    _write_dns_audit_payload(tmp_path, stale)
    stale_audit = DashboardAudit(tmp_path)
    stale_audit.audit_dns_failures()
    assert "dns-health-stale" in {
        finding.code for finding in stale_audit.report.degradations
    }
    assert "dns-health-stale" not in {
        finding.code for finding in stale_audit.report.errors
    }
    assert "dns-health-partial" in {
        finding.code for finding in stale_audit.report.warnings
    }

    invalid = _dns_audit_payload()
    invalid["coverage"].update(eligible_jobs=2, pending_jobs=1)
    _write_dns_audit_payload(tmp_path, invalid)
    invalid_audit = DashboardAudit(tmp_path)
    invalid_audit.audit_dns_failures()
    assert "dns-health-false-complete" in {
        finding.code for finding in invalid_audit.report.errors
    }


def test_dns_audit_rejects_boundary_identity_and_membership_drift(tmp_path):
    payload = _dns_audit_payload()
    payload["coverage"]["discovery_end_exclusive"] = _dns_iso(
        datetime.now(timezone.utc) - timedelta(seconds=1)
    )
    payload["evidence"]["items"][0]["id"] = "b" * 64
    payload["evidence"]["items"][0]["window_ids"] = ["720h"]
    _write_dns_audit_payload(tmp_path, payload)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    codes = {finding.code for finding in audit.report.errors}
    assert {
        "dns-health-discovery-window",
        "dns-health-evidence-id",
        "dns-health-evidence-window",
    } <= codes


def test_dns_audit_enforces_the_public_payload_budget(tmp_path, monkeypatch):
    _write_dns_audit_payload(tmp_path, _dns_audit_payload())
    monkeypatch.setattr(audit_module, "DNS_FAILURES_MAX_BYTES", 1)
    audit = DashboardAudit(tmp_path)

    audit.audit_dns_failures()

    assert "dns-health-payload-budget" in {
        finding.code for finding in audit.report.errors
    }


def _ci_health_rate_build(*, passed=8, failed=2, skipped=3):
    ran = passed + failed
    ratio = round(passed / ran, 4) if ran else 0.0
    return {
        "build_number": 123,
        "total_tests": passed + failed + skipped,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "pass_rate": ratio,
        "test_pass_rate_pct": round(passed / ran * 100, 2) if ran else 0.0,
        "test_pass_rate_basis": "pytest_assertions_excluding_skipped",
    }


def _analytics_rate_summary(*, passed=1, terminal=2):
    pct = round(passed / terminal * 100, 1) if terminal else 0.0
    return {
        "total_builds": terminal,
        "terminal_builds": terminal,
        "passed": passed,
        "failed": terminal - passed,
        "pass_rate": pct,
        "build_pass_rate_pct": pct,
        "build_pass_rate_basis": "terminal_mi_job_attempts_all_green",
    }


def _producer_mi_rate_fixture():
    from vllm import collect_analytics as collector

    now = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    raw_builds = []
    for number, source_state, mi_state in (
        (1001, "failed", "passed"), (1002, "passed", "passed"),
        (1003, "failed", "failed"), (1004, "running", "passed"),
    ):
        jobs = [{
            "id": f"00000000-0000-0000-0000-{number:06d}{index:06d}",
            "type": "script", "name": f":amd: (MI300) Engine Suite {index}",
            "agent_query_rules": ["queue=amd_mi300_1"],
            "state": mi_state if index == 0 else "passed",
            "started_at": "2026-10-09T10:05:00Z", "finished_at": "2026-10-09T10:06:00Z",
        } for index in range(12)]
        jobs.extend([
            {"type": "script", "name": ":nvidia: (H100) Foreign GPU Failure",
             "agent_query_rules": ["queue=h100"], "state": "passed" if source_state == "passed" else "failed"},
            {"type": "script", "name": ":computer: (CPU) Foreign CPU Failure",
             "agent_query_rules": ["queue=cpu"], "state": "passed" if source_state == "passed" else "failed"},
        ])
        raw_builds.append({
            "number": number, "state": source_state, "branch": "main", "commit": "a" * 40,
            "message": "Full CI run - nightly", "created_at": "2026-10-09T10:00:00Z",
            "finished_at": "2026-10-09T10:30:00Z" if source_state != "running" else None,
            "jobs": jobs,
        })
    builds = collector.summarize_pipeline_builds("ci", raw_builds)
    rankings = collector.compute_job_rankings(builds)
    block = {
        "pipeline": "ci", "job_scope": "amd_gpu", "hardware_scope": "amd_mi_gpu",
        "pass_rate_contract_version": collector.PASS_RATE_CONTRACT_VERSION,
        "builds": builds, "summary": collector.compute_summary(builds, rankings),
        "default_window": "30d", "windows": collector.compute_window_blocks(builds, 30, now=now),
    }
    return raw_builds, block


def test_analytics_rate_audit_accepts_actual_producer_mi_outcomes_when_foreign_gpu_fails(tmp_path):
    from vllm.ci.public_analytics import project_public_analytics

    raw_builds, block = _producer_mi_rate_fixture()
    normalized = {row["number"]: row for row in block["builds"]}
    assert raw_builds[0]["state"] == normalized[1001]["source_state"] == "failed"
    assert normalized[1001]["state"] == "passed"
    assert all(row["total_jobs"] == 12 for row in normalized.values())
    assert block["summary"]["terminal_builds"] == 3
    assert block["summary"]["passed"] == 2
    assert block["summary"]["build_pass_rate_pct"] == 66.7
    global_terminal = [row for row in raw_builds if row["state"] in {"passed", "failed"}]
    assert round(sum(row["state"] == "passed" for row in global_terminal) / len(global_terminal) * 100, 1) == 33.3
    assert all(window["summary"]["build_pass_rate_pct"] == 66.7 for window in block["windows"].values())
    public = project_public_analytics({"ci": block})["ci"]
    for summary in [public["summary"], *(window["summary"] for window in public["windows"].values())]:
        assert summary["build_pass_rate_basis"] == "terminal_mi_job_attempts_all_green"
        assert (summary["terminal_builds"], summary["passed"], summary["failed"], summary["build_pass_rate_pct"]) == (3, 2, 1, 66.7)
    public_builds = {row["number"]: row for row in public["builds"]}
    assert public_builds[1001]["source_state"] == "failed"
    assert public_builds[1001]["state"] == "passed"
    assert all(row["total_jobs"] == 12 for row in public_builds.values())
    path = tmp_path / "data/vllm/ci/analytics.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"ci": block}))
    audit = DashboardAudit(tmp_path)
    audit.audit_analytics()
    assert not [finding for finding in audit.report.errors
                if "pass-rate" in finding.code or finding.code == "analytics-runtime-hardware-scope"]


@pytest.mark.parametrize("cohort", ["summary", "1d", "3d", "7d", "14d", "30d"])
def test_analytics_rate_audit_rejects_global_build_basis_in_each_producer_mi_cohort(tmp_path, cohort):
    _, block = _producer_mi_rate_fixture()
    summary = block["summary"] if cohort == "summary" else block["windows"][cohort]["summary"]
    summary["build_pass_rate_basis"] = "terminal_build_state_all_green"
    path = tmp_path / "data/vllm/ci/analytics.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"ci": block}))
    audit = DashboardAudit(tmp_path)
    audit.audit_analytics()
    failures = [finding for finding in audit.report.errors if finding.code == "analytics-build-pass-rate-basis"]
    label = "ci.summary" if cohort == "summary" else f"ci.windows[{cohort!r}].summary"
    assert len(failures) == 1 and failures[0].message.startswith(label + " ")


def _write_rate_contract_fixtures(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    health = {"pass_rate_contract_version": 1}
    for side in ("amd", "upstream"):
        health[side] = {
            "latest_build": _ci_health_rate_build(),
            "latest_test_signal_build": _ci_health_rate_build(),
            "latest_pipeline_build": _ci_health_rate_build(
                passed=0,
                failed=0,
                skipped=0,
            ),
            "builds": [_ci_health_rate_build()],
        }
    (ci / "ci_health.json").write_text(json.dumps(health))

    analytics = {}
    for slug in ("ci",):
        analytics[slug] = {
            "pass_rate_contract_version": 1,
            "summary": _analytics_rate_summary(),
            "builds": [{"number": 123, "total_jobs": 0, "jobs": []}],
            "default_window": "1d",
            "windows": {
                "1d": {
                    "summary": _analytics_rate_summary(passed=0, terminal=0),
                    "builds": [],
                }
            },
        }
    (ci / "analytics.json").write_text(json.dumps(analytics))

    project = tmp_path / "data/vllm"
    assertions = {"total": 13, "passed": 8, "failed": 2, "skipped": 3}
    platform = {
        "summary": {
            "pass_rate": 80.0,
            "test_assertions": assertions,
            "test_pass_rate_pct": 80.0,
            "test_pass_rate_basis": "pytest_assertions_excluding_skipped",
        }
    }
    (project / "test_results.json").write_text(
        json.dumps(
            {
                "pass_rate_contract_version": 1,
                "rocm": platform,
                "cuda": copy.deepcopy(platform),
            }
        )
    )
    return health, analytics


def test_dashboard_audit_accepts_explicit_pass_rate_contracts(tmp_path):
    _write_rate_contract_fixtures(tmp_path)
    audit = DashboardAudit(tmp_path)

    audit.audit_ci_health()
    audit.audit_analytics()
    audit.audit_root_test_results()

    assert not [
        finding
        for finding in audit.report.errors
        if "pass-rate" in finding.code
    ]


def test_unattested_amd_sources_degrade_ci_core(tmp_path):
    health, _ = _write_rate_contract_fixtures(tmp_path)
    health["source_attestation"] = {"unattested_job_count": 2, "unattested_jobs": []}
    (tmp_path / "data/vllm/ci/ci_health.json").write_text(json.dumps(health))
    audit = DashboardAudit(tmp_path)

    audit.audit_ci_health()

    assert [f.code for f in audit.report.degradations] == ["ci-health-unattested-sources"]


def test_dashboard_audit_rejects_pass_rate_contract_drift(tmp_path):
    health, analytics = _write_rate_contract_fixtures(tmp_path)
    health["amd"]["builds"][0]["test_pass_rate_pct"] = 70.0
    (tmp_path / "data/vllm/ci/ci_health.json").write_text(json.dumps(health))

    analytics["ci"]["summary"]["build_pass_rate_basis"] = "all_builds"
    analytics["ci"]["summary"]["pass_rate"] = 49.0
    analytics["ci"]["summary"]["build_pass_rate_pct"] = 101.0
    analytics["ci"]["windows"]["1d"]["summary"] = _analytics_rate_summary()
    analytics["ci"]["windows"]["1d"]["summary"]["build_pass_rate_pct"] = 40.0
    analytics["ci"]["windows"]["1d"]["summary"]["pass_rate"] = 40.0
    (tmp_path / "data/vllm/ci/analytics.json").write_text(json.dumps(analytics))

    test_results_path = tmp_path / "data/vllm/test_results.json"
    test_results = json.loads(test_results_path.read_text())
    summary = test_results["rocm"]["summary"]
    summary["test_assertions"]["total"] = 12
    summary["test_pass_rate_basis"] = "job_outcomes"
    summary["test_pass_rate_pct"] = 75.0
    test_results_path.write_text(json.dumps(test_results))

    audit = DashboardAudit(tmp_path)
    audit.audit_ci_health()
    audit.audit_analytics()
    audit.audit_root_test_results()
    codes = {finding.code for finding in audit.report.errors}

    assert {
        "ci-health-test-pass-rate-math",
        "ci-health-test-pass-rate-alias",
        "analytics-build-pass-rate-basis",
        "analytics-build-pass-rate-pct",
        "analytics-build-pass-rate-math",
        "analytics-build-pass-rate-alias",
        "root-test-results-test-pass-rate-counts",
        "root-test-results-test-pass-rate-basis",
        "root-test-results-test-pass-rate-math",
        "root-test-results-test-pass-rate-alias",
    } <= codes


def test_dashboard_audit_warns_but_accepts_unversioned_pass_rate_payloads(
    tmp_path,
):
    health, analytics = _write_rate_contract_fixtures(tmp_path)
    health.pop("pass_rate_contract_version")
    for block in (health["amd"], health["upstream"]):
        rows = [
            block["latest_build"],
            block["latest_test_signal_build"],
            block["latest_pipeline_build"],
            *block["builds"],
        ]
        for row in rows:
            row.pop("test_pass_rate_pct")
            row.pop("test_pass_rate_basis")
    for block in analytics.values():
        block.pop("pass_rate_contract_version")
        block["summary"].pop("build_pass_rate_pct")
        block["summary"].pop("build_pass_rate_basis")
    (tmp_path / "data/vllm/ci/ci_health.json").write_text(json.dumps(health))
    (tmp_path / "data/vllm/ci/analytics.json").write_text(json.dumps(analytics))

    test_results_path = tmp_path / "data/vllm/test_results.json"
    test_results = json.loads(test_results_path.read_text())
    test_results.pop("pass_rate_contract_version")
    for platform in ("rocm", "cuda"):
        summary = test_results[platform]["summary"]
        summary.pop("test_pass_rate_pct")
        summary.pop("test_pass_rate_basis")
        summary.pop("test_assertions")
    test_results_path.write_text(json.dumps(test_results))

    audit = DashboardAudit(tmp_path)
    audit.audit_ci_health()
    audit.audit_analytics()
    audit.audit_root_test_results()

    assert not [
        finding for finding in audit.report.errors if "pass-rate" in finding.code
    ]
    warning_codes = [finding.code for finding in audit.report.warnings]
    assert warning_codes.count("ci-health-pass-rate-contract-legacy") == 1
    assert warning_codes.count("analytics-pass-rate-contract-legacy") == 1
    assert warning_codes.count("root-test-results-pass-rate-contract-legacy") == 1


def test_dashboard_audit_rejects_unknown_pass_rate_contract_versions(tmp_path):
    health, analytics = _write_rate_contract_fixtures(tmp_path)
    health["pass_rate_contract_version"] = 2
    for block in analytics.values():
        block["pass_rate_contract_version"] = 2
    (tmp_path / "data/vllm/ci/ci_health.json").write_text(json.dumps(health))
    (tmp_path / "data/vllm/ci/analytics.json").write_text(json.dumps(analytics))

    test_results_path = tmp_path / "data/vllm/test_results.json"
    test_results = json.loads(test_results_path.read_text())
    test_results["pass_rate_contract_version"] = 2
    test_results_path.write_text(json.dumps(test_results))

    audit = DashboardAudit(tmp_path)
    audit.audit_ci_health()
    audit.audit_analytics()
    audit.audit_root_test_results()
    error_codes = [finding.code for finding in audit.report.errors]

    assert error_codes.count("ci-health-pass-rate-contract-version") == 1
    assert error_codes.count("analytics-pass-rate-contract-version") == 1
    assert error_codes.count("root-test-results-pass-rate-contract-version") == 1


def test_dashboard_audit_requires_workload_mapping_v2_ranges():
    spec = next(
        item for item in DATA_SPECS
        if item.relpath == "data/vllm/ci/workload_mapping.json"
    )
    assert {
        "schema_version",
        "generated_at",
        "coverage",
        "repositories",
        "window",
        "scope",
        "totals",
        "hourly",
        "daily",
    } <= set(spec.required_keys)
    assert "scripts/vllm/collect_workload_mapping.py" in spec.producers


def test_data_audit_leaves_code_contracts_to_the_code_contract_mode(tmp_path, monkeypatch, capsys):
    """Workflow, frontend and lineage lint gates code in CI, never a data run."""
    code_only = {"missing-active-frontend-asset", "missing-producer", "missing-consumer"}

    data_codes = {finding.code for finding in DashboardAudit(tmp_path).run().findings}
    assert "missing-data-file" in data_codes
    assert not data_codes & code_only
    assert not any(code.startswith("workflow-") for code in data_codes)

    monkeypatch.setattr(audit_module, "ROOT", tmp_path)
    assert audit_module.main(["--code-contract", "--format", "json"]) == 1
    contract_codes = {row["code"] for row in json.loads(capsys.readouterr().out)["errors"]}
    assert code_only <= contract_codes
    assert "missing-data-file" not in contract_codes


def test_one_crashing_data_check_becomes_a_finding_and_the_rest_still_run(tmp_path, monkeypatch):
    monkeypatch.setattr(
        DashboardAudit, "audit_analytics", lambda self: [][0]
    )

    report = DashboardAudit(tmp_path).run()

    [crash] = [finding for finding in report.errors if finding.code == "audit-check-crashed"]
    assert crash.context == {"check": "audit_analytics", "surfaces": ["ci_analytics"]}
    assert "IndexError" in crash.message
    assert "docker_builds" in report.metrics or any(
        finding.code.startswith("docker-builds-") for finding in report.findings
    )


def test_publication_state_the_audit_cannot_read_is_a_finding(tmp_path, monkeypatch):
    def broken(self):
        if self._fallback_surfaces_cache is None:
            raise KeyError("fallback_since")
        return self._fallback_surfaces_cache

    monkeypatch.setattr(DashboardAudit, "fallback_surfaces", broken)

    report = DashboardAudit(tmp_path).run()

    assert "publication-state-invalid" in {finding.code for finding in report.errors}


def test_publication_gate_fails_only_for_never_publishable_findings(monkeypatch, capsys):
    routed = Finding("error", "matrix-summary", "summary drift", "data/vllm/ci/amd_test_matrix.json")
    unknown = Finding("error", "brand-new-audit-code", "nothing owns this")
    unsafe = Finding("error", "public-manifest-invalid", "manifest unreadable")

    monkeypatch.setattr(
        audit_module, "run_audit", lambda _root: AuditReport(findings=[routed, unknown])
    )
    assert audit_module.main([]) == 1
    assert audit_module.main(["--publication-gate"]) == 0
    monkeypatch.setattr(
        audit_module, "run_audit", lambda _root: AuditReport(findings=[routed, unsafe])
    )
    assert audit_module.main(["--publication-gate"]) == 1
    capsys.readouterr()


def test_full_audit_agrees_with_a_state_that_published_an_unattributed_finding(
    tmp_path, monkeypatch, capsys,
):
    """Deploy-only recovery re-audits a published state and must not refuse it."""
    def report(_root):
        return AuditReport(findings=[Finding("error", "brand-new-audit-code", "nothing owns this")])

    monkeypatch.setattr(audit_module, "ROOT", tmp_path)
    monkeypatch.setattr(audit_module, "run_audit", report)
    assert audit_module.main([]) == 1

    state = tmp_path / "data/vllm/ci/publication_state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"final_degradations": [
        {"code": "brand-new-audit-code", "context": {"tolerated": True}},
    ]}))
    assert audit_module.main([]) == 0
    capsys.readouterr()


def test_degradation_is_reported_but_does_not_fail_the_cli(monkeypatch, capsys):
    finding = Finding(
        "degradation",
        "fresh-data-incomplete",
        "fresh data remains useful but needs attention",
        "data/example.json",
    )
    report = AuditReport(findings=[finding])

    assert report.errors == []
    assert report.warnings == []
    assert report.degradations == [finding]
    assert report.as_dict()["degradations"] == [finding.as_dict()]
    rendered = format_text(report)
    assert "Degradations: 1" in rendered
    assert "DEGRADATION" in rendered
    assert "fresh-data-incomplete" in rendered

    monkeypatch.setattr(audit_module, "run_audit", lambda _root: report)
    assert audit_module.main([]) == 0
    assert audit_module.main(["--strict-warnings"]) == 0
    assert "Degradations: 1" in capsys.readouterr().out


def test_complete_same_commit_unused_shard_base_is_a_degradation(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)
    result_name = "2026-08-12_amd.jsonl"
    (results / result_name).write_text(
        json.dumps({"job_name": "mi300_1: Observed Group"}) + "\n"
    )
    (ci / "shard_bases.json").write_text(json.dumps(["required sharded group"]))
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": ["required sharded group"],
                "pipelines": {"amd": ["required sharded group"], "upstream": []},
                "evidence": {
                    "pipeline": "amd",
                    "build_number": 100,
                    "build_commit": "a" * 40,
                    "build_state": "passed",
                    "result_file": result_name,
                    "roster_complete": True,
                    "job_names": ["mi300_1: Observed Group"],
                },
                "definitions": [
                    {
                        "base": "required sharded group",
                        "pipeline": "amd",
                        "optional": False,
                    }
                ],
            }
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert audit.report.errors == []
    assert [finding.code for finding in audit.report.degradations] == [
        "shard-bases-unused"
    ]


def test_nested_decorated_runtime_shard_satisfies_shard_base_audit(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)
    result_name = "2026-08-20_amd.jsonl"
    runtime_name = (
        "mi300_1: :amd: (MI300) Attention Kernels Shard 1"
    )
    (results / result_name).write_text(
        json.dumps({"job_name": runtime_name}) + "\n"
    )
    (ci / "shard_bases.json").write_text(
        json.dumps(["attention kernels shard"])
    )
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": ["attention kernels shard"],
                "pipelines": {
                    "amd": ["attention kernels shard"],
                    "upstream": [],
                },
                "evidence": {
                    "pipeline": "amd",
                    "build_number": 12275,
                    "build_commit": "a" * 40,
                    "build_state": "passed",
                    "result_file": result_name,
                    "roster_complete": True,
                    "job_names": [runtime_name],
                },
                "definitions": [
                    {
                        "base": "attention kernels shard",
                        "pipeline": "amd",
                        "optional": False,
                    }
                ],
            }
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert "shard-bases-unused" not in {
        finding.code for finding in audit.report.findings
    }


def _manifest_descriptor(path: Path) -> dict[str, object]:
    payload = path.read_bytes()
    return {
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def _write_legacy_ci_manifest(root: Path) -> dict[str, dict[str, object]]:
    manifest = {}
    for relative in LEGACY_CI_SURFACE_SPEC.required_paths:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"selection": "legacy", "path": relative}) + "\n")
        manifest[relative] = _manifest_descriptor(path)
    return manifest


def _write_publication_state(root: Path, payload: dict) -> Path:
    path = root / "data/vllm/ci/publication_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def _write_pre_queue_split_fallback_state(
    root: Path,
    *,
    fallback_since: str | None = None,
) -> tuple[Path, dict[str, Path]]:
    paths: dict[str, Path] = {}
    entries = {}
    for relative in (
        *PRE_QUEUE_SPLIT_SURFACE_SPEC.required_paths,
        *PRE_QUEUE_SPLIT_SURFACE_SPEC.optional_paths,
    ):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"selection": "v4-queue-fallback", "path": relative})
            + "\n"
        )
        paths[relative] = path
        entries[relative] = _manifest_descriptor(path)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    since = fallback_since or now
    state_path = _write_publication_state(
        root,
        {
            "schema_version": 2,
            "surface_contract_version": (
                PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION
            ),
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["queue"],
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": ["queue"],
            "degraded_since": {"queue": since},
            "fallback_since": {"queue": since},
            "fallback_max_age_hours": 36,
            "restored_manifest": {"queue": entries},
            "restored_paths": {"queue": sorted(entries)},
        },
    )
    return state_path, paths


def _write_attested_split_fallback_state(
    root: Path,
    fallback_surface: str | tuple[str, ...],
    specs: dict[str, SurfaceSpec],
) -> Path:
    fallback_surfaces = (
        (fallback_surface,)
        if isinstance(fallback_surface, str)
        else fallback_surface
    )
    manifests = {}
    for surface in fallback_surfaces:
        spec = specs[surface]
        paths = set(spec.required_paths)
        paths.update(
            relative
            for relative in spec.optional_paths
            if (root / relative).is_file()
        )
        paths.update(
            candidate.relative_to(root).as_posix()
            for pattern in spec.globs
            for candidate in root.glob(pattern)
            if candidate.is_file()
        )
        manifests[surface] = {
            relative: _manifest_descriptor(root / relative)
            for relative in sorted(paths)
        }
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _write_publication_state(
        root,
        {
            "schema_version": 2,
            "surface_contract_version": audit_module.SURFACE_CONTRACT_VERSION,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": list(fallback_surfaces),
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": list(fallback_surfaces),
            "degraded_since": {
                surface: now for surface in fallback_surfaces
            },
            "fallback_since": {
                surface: now for surface in fallback_surfaces
            },
            "fallback_max_age_hours": 36,
            "restored_manifest": manifests,
            "restored_paths": {
                surface: sorted(entries)
                for surface, entries in manifests.items()
            },
        },
    )


def _write_split_build_alignment_fixtures(
    root: Path,
    *,
    analytics_build: int,
    core_build: int,
) -> dict[str, SurfaceSpec]:
    ci = root / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)

    jobs = [{"state": "passed"} for _ in range(12)]

    def analytics_row(number: int) -> dict:
        return {
            "number": number,
            "source": "test_results",
            "total_jobs": len(jobs),
            "passed": len(jobs),
            "failed": 0,
            "soft_failed": 0,
            "skipped": 0,
            "jobs": jobs,
        }

    builds = [analytics_row(analytics_build), analytics_row(analytics_build - 1)]
    windows = {
        name: {"builds": builds}
        for name in ("1d", "3d", "7d", "14d", "30d")
    }
    (ci / "analytics.json").write_text(
        json.dumps({
            slug: {
                "builds": builds,
                "default_window": "1d",
                "windows": windows,
            }
            for slug in ("amd-ci", "ci")
        })
    )
    for suffix in ("amd", "upstream"):
        (results / f"2026-08-21_{suffix}.jsonl").write_text(
            json.dumps({"build_number": core_build, "job_name": "smoke"})
            + "\n"
        )

    (ci / "ci_health.json").write_text(
        json.dumps({
            "amd": {
                "latest_build": {
                    "build_number": core_build,
                    "by_hardware": {"mi300": {"groups": 1}},
                }
            }
        })
    )
    (ci / "parity_report.json").write_text(
        json.dumps({
            "job_groups": [{
                "name": "smoke",
                "hardware": ["mi300"],
                "amd": {"total": 1},
                "hw_failures": {},
            }]
        })
    )
    (ci / "amd_test_matrix.json").write_text(
        json.dumps({
            "source": {"latest_build_number": core_build},
            "summary": {
                "unique_groups": 1,
                "architecture_count": 1,
                "hardware_cells": 1,
                "latest_matched_cells": 1,
                "passing_cells": 1,
                "failing_cells": 0,
                "waiting_cells": 0,
                "unknown_cells": 0,
                "fully_shared_groups": 1,
                "single_arch_groups": 1,
                "multi_variant_cells": 0,
            },
            "architectures": [{
                "id": "mi300",
                "label": "MI300",
                "group_count": 1,
                "nightly_match_count": 1,
            }],
            "rows": [{
                "title": "smoke",
                "coverage_count": 1,
                "nightly_coverage_count": 1,
                "cells": {
                    "mi300": {
                        "exists": True,
                        "latest_matched": True,
                        "latest_state": "passed",
                    }
                },
            }],
        })
    )

    return {
        "ci_analytics": SurfaceSpec(
            required_paths=("data/vllm/ci/analytics.json",),
        ),
        "ci_core": SurfaceSpec(
            required_paths=(
                "data/vllm/ci/amd_test_matrix.json",
                "data/vllm/ci/ci_health.json",
                    ),
            globs=("data/vllm/ci/test_results/*.jsonl",),
        ),
    }


@pytest.mark.parametrize(
    ("fallback_surface", "analytics_build", "core_build"),
    (
        ("ci_analytics", 100, 101),
        ("ci_core", 101, 100),
    ),
)
def test_attested_split_fallback_allows_directional_build_skew(
    tmp_path,
    monkeypatch,
    fallback_surface,
    analytics_build,
    core_build,
):
    specs = _write_split_build_alignment_fixtures(
        tmp_path,
        analytics_build=analytics_build,
        core_build=core_build,
    )
    monkeypatch.setattr(audit_module, "SURFACE_SPECS", specs)
    state_path = _write_attested_split_fallback_state(
        tmp_path,
        fallback_surface,
        specs,
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)
    audit.audit_analytics()
    audit.audit_amd_matrix()

    target_errors = {
        finding.code
        for finding in audit.report.errors
        if finding.code in {
            "analytics-jsonl-build-mismatch",
            "matrix-analytics-build",
        }
    }
    skew_warnings = [
        finding
        for finding in audit.report.warnings
        if finding.code.endswith("-fallback-skew")
    ]
    assert target_errors == set()
    assert [finding.code for finding in skew_warnings].count(
        "analytics-jsonl-build-mismatch-fallback-skew"
    ) == 1
    assert [finding.code for finding in skew_warnings].count(
        "matrix-analytics-build-fallback-skew"
    ) == 1
    assert {
        finding.context["fallback_surface"] for finding in skew_warnings
    } == {fallback_surface}
    assert {finding.context["pipeline"] for finding in skew_warnings} == {"amd"}


@pytest.mark.parametrize("state_kind", ("missing", "tampered", "both"))
def test_split_build_mismatch_requires_valid_restore_attestation(
    tmp_path,
    monkeypatch,
    state_kind,
):
    specs = _write_split_build_alignment_fixtures(
        tmp_path,
        analytics_build=100,
        core_build=101,
    )
    monkeypatch.setattr(audit_module, "SURFACE_SPECS", specs)
    state_path = tmp_path / "data/vllm/ci/publication_state.json"
    if state_kind == "tampered":
        state_path = _write_attested_split_fallback_state(
            tmp_path,
            "ci_analytics",
            specs,
        )
        analytics_path = tmp_path / "data/vllm/ci/analytics.json"
        analytics_path.write_text(analytics_path.read_text() + "\n")
    elif state_kind == "both":
        state_path = _write_attested_split_fallback_state(
            tmp_path,
            ("ci_analytics", "ci_core"),
            specs,
        )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)
    audit.audit_analytics()
    audit.audit_amd_matrix()
    error_codes = [finding.code for finding in audit.report.errors]

    assert error_codes.count("analytics-jsonl-build-mismatch") == 1
    assert error_codes.count("matrix-analytics-build") == 1
    assert {
        finding.context.get("pipeline")
        for finding in audit.report.errors
        if finding.code in {
            "analytics-jsonl-build-mismatch",
            "matrix-analytics-build",
        }
    } == {"amd"}
    if state_kind == "tampered":
        assert "publication-fallback-manifest-mismatch" in error_codes


def _write_pre_analytics_gating_only_repo(
    root: Path,
) -> tuple[Path, Path]:
    entries = {}
    nightly = root / "data/vllm/ci/gating_nightlies.json"
    for relative in CI_GATING_SURFACE_SPEC.required_paths:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"surface": "ci_gating", "path": relative}) + "\n")
        if relative in PRE_ANALYTICS_CI_GATING_SURFACE_SPEC.required_paths:
            entries[relative] = _manifest_descriptor(path)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        root,
        {
            "schema_version": 2,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["ci_gating"],
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": ["ci_gating"],
            "degraded_since": {"ci_gating": now},
            "fallback_since": {"ci_gating": now},
            "fallback_max_age_hours": 36,
            "restored_manifest": {"ci_gating": entries},
            "restored_paths": {"ci_gating": sorted(entries)},
        },
    )
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "audit-test@example.com"],
        cwd=root,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Audit Test"],
        cwd=root,
        check=True,
    )
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=root,
        check=True,
    )
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        ["git", "commit", "-m", "pre-analytics gating-only fallback"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return state_path, nightly


def test_schema_v2_mixed_state_expires_only_fallback_surfaces(
    tmp_path, monkeypatch
):
    fresh_path = tmp_path / "data/fresh.json"
    fallback_path = tmp_path / "data/fallback.json"
    fresh_path.parent.mkdir(parents=True)
    fresh_path.write_text('{"selection":"fresh"}\n')
    fallback_path.write_text('{"selection":"fallback"}\n')
    monkeypatch.setattr(
        audit_module,
        "SURFACE_SPECS",
        {
            "fresh": SurfaceSpec(required_paths=("data/fresh.json",)),
            "fallback": SurfaceSpec(required_paths=("data/fallback.json",)),
        },
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 2,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "mixed",
            "degraded_surfaces": ["fallback", "fresh"],
            "fresh_degraded_surfaces": ["fresh"],
            "fallback_surfaces": ["fallback"],
            # A long-running fresh degradation remains visible but does not
            # consume the bounded last-known-good fallback budget.
            "degraded_since": {
                "fallback": now,
                "fresh": "2000-01-01T00:00:00Z",
            },
            "fallback_since": {"fallback": now},
            "fallback_max_age_hours": 36,
            "restored_manifest": {
                "fallback": {
                    "data/fallback.json": _manifest_descriptor(fallback_path),
                }
            },
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset({"fallback"})
    assert "publication-fallback-expired" not in {
        finding.code for finding in audit.report.errors
    }


def test_schema_v2_rejects_an_inconsistent_degraded_surface_union(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        audit_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/source.json",))},
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 2,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "degraded",
            "degraded_surfaces": ["ci"],
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": [],
            "degraded_since": {"ci": now},
            "fallback_since": {},
            "fallback_max_age_hours": 36,
            "restored_manifest": {},
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert [finding.code for finding in audit.report.errors] == [
        "publication-state-invalid"
    ]


def test_schema_v2_stale_source_waiver_applies_only_to_fallback(
    tmp_path, monkeypatch
):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    analytics = ci / "analytics.json"
    analytics.write_text("{}\n")
    (ci / "operations_v2.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "generated_at": "2026-08-12T12:00:00Z",
                "sources": {
                    "analytics": {
                        "path": "analytics.json",
                        "timestamp": "2026-08-11T12:00:00Z",
                        "timestamp_source": "generated_at",
                    }
                },
            }
        )
    )
    monkeypatch.setattr(
        audit_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/vllm/ci/analytics.json",))},
    )
    monkeypatch.setattr(audit_module, "SOURCE_SURFACES", {"analytics": "ci"})
    monkeypatch.setattr(
        audit_module,
        "OPERATIONS_FRESH_SOURCE_KEYS",
        frozenset({"analytics"}),
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def audit_with_selection(selection: str) -> DashboardAudit:
        is_fallback = selection == "fallback"
        state_path = _write_publication_state(
            tmp_path,
            {
                "schema_version": 2,
                "generated_at": now,
                "baseline_ref": "0" * 40,
                "mode": selection,
                "degraded_surfaces": ["ci"],
                "fresh_degraded_surfaces": [] if is_fallback else ["ci"],
                "fallback_surfaces": ["ci"] if is_fallback else [],
                "degraded_since": {"ci": now},
                "fallback_since": {"ci": now} if is_fallback else {},
                "fallback_max_age_hours": 36,
                "restored_manifest": (
                    {
                        "ci": {
                            "data/vllm/ci/analytics.json": _manifest_descriptor(
                                analytics
                            )
                        }
                    }
                    if is_fallback
                    else {}
                ),
            },
        )
        audit = DashboardAudit(tmp_path, publication_state_path=state_path)
        audit.audit_operations_v2()
        return audit

    fresh = audit_with_selection("degraded")
    fallback = audit_with_selection("fallback")

    assert "operations-stale-source" in {
        finding.code for finding in fresh.report.errors
    }
    assert "operations-stale-source-fallback" not in {
        finding.code for finding in fresh.report.warnings
    }
    assert "operations-stale-source" not in {
        finding.code for finding in fallback.report.errors
    }
    assert "operations-stale-source-fallback" in {
        finding.code for finding in fallback.report.warnings
    }


def _amd_signal_collection_audit(tmp_path, monkeypatch, *, collection_at, explicit=True,
                                 mutate_source=None, mutate_payload=None,
                                 raw_collection_at=None):
    """Audit a real CI observation whose last artifact-bearing nightly is old."""
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True, exist_ok=True)
    (ci / "ci_health.json").write_text(json.dumps({
        "generated_at": raw_collection_at or collection_at,
    }))
    source = {
        "path": "analytics.json",
        "timestamp": "2026-10-10T07:48:55Z",
        "timestamp_source": "amd_test_health.summary.latest_observed_at",
        "published": True,
    }
    if explicit:
        source.update({
            "collected_at": collection_at,
            "collection_timestamp_source": "ci_health.generated_at",
        })
    payload = {
        "schema_version": 2,
        "hardware_scope": "amd_mi_gpu",
        "generated_at": "2026-10-12T02:45:00Z",
        "sources": {
            "amd_test_signal": source,
            "ci_health": {
                "path": "ci_health.json",
                "timestamp": collection_at,
                "timestamp_source": "payload",
            },
        },
        "amd_test_health": {
            "hardware_scope": "amd_mi_gpu",
            "job_scope": "amd_gpu",
            "summary": {"latest_observed_at": source["timestamp"]},
        },
    }
    if mutate_source is not None:
        mutate_source(source)
    if mutate_payload is not None:
        mutate_payload(payload)
    (ci / "operations_v2.json").write_text(json.dumps(payload))
    monkeypatch.setattr(audit_module, "OPERATIONS_FRESH_SOURCE_KEYS",
                        frozenset({"amd_test_signal"}))
    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()
    return audit, payload


@pytest.mark.parametrize("explicit", [False, True])
def test_completed_nightly_age_does_not_block_a_fresh_collection(
    tmp_path, monkeypatch, explicit,
):
    audit, payload = _amd_signal_collection_audit(
        tmp_path, monkeypatch, collection_at="2026-10-12T02:35:00Z", explicit=explicit,
    )
    signal_findings = [finding for finding in audit.report.errors
                       if finding.context.get("source") == "amd_test_signal"]
    assert signal_findings == []
    assert payload["sources"]["amd_test_signal"]["timestamp"] == "2026-10-10T07:48:55Z"
    metrics = audit.report.metrics["operations_v2"]
    assert metrics["source_age_hours"]["amd_test_signal"] == 0.17
    assert metrics["result_age_hours"]["amd_test_signal"] == 42.93


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("collection_at,stale", [
    ("2026-10-10T14:45:00Z", False),
    ("2026-10-10T14:44:59Z", True),
])
def test_amd_signal_collection_retains_the_exact_36_hour_limit(
    tmp_path, monkeypatch, explicit, collection_at, stale,
):
    audit, _ = _amd_signal_collection_audit(
        tmp_path, monkeypatch, collection_at=collection_at, explicit=explicit,
    )
    errors = [finding for finding in audit.report.errors
              if finding.context.get("source") == "amd_test_signal"]
    assert [finding.code for finding in errors] == (["operations-stale-source"] if stale else [])


@pytest.mark.parametrize("mutation", [
    lambda source: source.pop("collected_at"),
    lambda source: source.pop("collection_timestamp_source"),
    lambda source: source.update(collected_at="2026-10-12T02:45:00Z"),
    lambda source: source.update(collected_at="2026-10-12T02:35:00"),
    lambda source: source.update(collection_timestamp_source="file_mtime"),
    lambda source: source.update(collection_timestamp_source="generated_at"),
    lambda source: source.update(timestamp="2026-10-12T02:35:00Z"),
    lambda source: source.update(timestamp="2026-10-10T07:48:55"),
    lambda source: source.update(timestamp_source="payload"),
])
def test_amd_signal_collection_rejects_restamped_or_incomplete_provenance(
    tmp_path, monkeypatch, mutation,
):
    audit, _ = _amd_signal_collection_audit(
        tmp_path, monkeypatch, collection_at="2026-10-12T02:35:00Z",
        mutate_source=mutation,
    )
    assert "operations-source-provenance" in {
        finding.code for finding in audit.report.errors
        if finding.context.get("source") == "amd_test_signal"
    }


@pytest.mark.parametrize("explicit", [False, True])
def test_amd_signal_collection_rejects_embedded_clock_that_disagrees_with_raw_source(
    tmp_path, monkeypatch, explicit,
):
    audit, _ = _amd_signal_collection_audit(
        tmp_path, monkeypatch, collection_at="2026-10-12T02:35:00Z", explicit=explicit,
        raw_collection_at="2026-10-10T02:35:00Z",
    )
    assert "operations-source-provenance" in {
        finding.code for finding in audit.report.errors
        if finding.context.get("source") == "amd_test_signal"
    }


@pytest.mark.parametrize("mutation", [
    lambda payload: payload["sources"]["ci_health"].update(timestamp_source="file_mtime"),
    lambda payload: payload["sources"]["ci_health"].update(path="analytics.json"),
    lambda payload: payload["sources"]["ci_health"].update(timestamp=None),
    lambda payload: payload["amd_test_health"]["summary"].update(latest_observed_at=None),
])
def test_legacy_amd_signal_collection_requires_actual_ci_payload_provenance(
    tmp_path, monkeypatch, mutation,
):
    audit, _ = _amd_signal_collection_audit(
        tmp_path, monkeypatch, collection_at="2026-10-12T02:35:00Z", explicit=False,
        mutate_payload=mutation,
    )
    assert "operations-source-provenance" in {
        finding.code for finding in audit.report.errors
        if finding.context.get("source") == "amd_test_signal"
    }


def test_amd_signal_collection_rejects_future_collection_observation(tmp_path, monkeypatch):
    audit, _ = _amd_signal_collection_audit(
        tmp_path, monkeypatch, collection_at="2026-10-12T04:00:00Z",
    )
    assert "operations-source-from-future" in {
        finding.code for finding in audit.report.errors
        if finding.context.get("source") == "amd_test_signal"
    }


def test_amd_signal_collection_rejects_result_newer_than_its_collection(tmp_path, monkeypatch):
    def future_result(payload):
        payload["sources"]["amd_test_signal"]["timestamp"] = "2026-10-12T04:00:00Z"
        payload["amd_test_health"]["summary"]["latest_observed_at"] = "2026-10-12T04:00:00Z"

    audit, _ = _amd_signal_collection_audit(
        tmp_path, monkeypatch, collection_at="2026-10-12T02:35:00Z",
        mutate_payload=future_result,
    )
    assert "operations-source-provenance" in {
        finding.code for finding in audit.report.errors
        if finding.context.get("source") == "amd_test_signal"
    }


def test_schema_v1_legacy_ci_manifest_returns_split_child_fallbacks(tmp_path):
    manifest = _write_legacy_ci_manifest(tmp_path)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 1,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["ci"],
            "degraded_since": {"ci": now},
            "fallback_max_age_hours": 36,
            "restored_manifest": {"ci": manifest},
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset(
        {"ci_core", "ci_analytics"}
    )
    assert audit.report.errors == []


def test_schema_v1_legacy_ci_manifest_is_verified_before_partition(tmp_path):
    manifest = _write_legacy_ci_manifest(tmp_path)
    changed = tmp_path / LEGACY_CI_SURFACE_SPEC.required_paths[0]
    changed.write_text('{"selection":"tampered"}\n')
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 1,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["ci"],
            "degraded_since": {"ci": now},
            "fallback_max_age_hours": 36,
            "restored_manifest": {"ci": manifest},
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert "publication-fallback-manifest-mismatch" in {
        finding.code for finding in audit.report.errors
    }


def test_schema_v2_rejects_legacy_ci_alias(tmp_path):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 2,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["ci"],
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": ["ci"],
            "degraded_since": {"ci": now},
            "fallback_since": {"ci": now},
            "fallback_max_age_hours": 36,
            "restored_manifest": {"ci": {}},
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert [finding.code for finding in audit.report.errors] == [
        "publication-state-invalid"
    ]


def test_schema_v2_rejects_unknown_explicit_surface_contract(tmp_path):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 2,
            "surface_contract_version": 999,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "degraded",
            "degraded_surfaces": ["ci_core"],
            "fresh_degraded_surfaces": ["ci_core"],
            "fallback_surfaces": [],
            "degraded_since": {"ci_core": now},
            "fallback_since": {},
            "fallback_max_age_hours": 36,
            "restored_manifest": {},
            "restored_paths": {},
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert [finding.code for finding in audit.report.errors] == [
        "publication-state-invalid"
    ]


def _write_parity_override_fallback_fixture(root: Path, *, historical: bool):
    specs = (audit_module.PRE_PARITY_OVERRIDES_SURFACE_SPECS
             if historical else audit_module.SURFACE_SPECS)
    for surface in ("ci_core", "ci_analytics"):
        for relative in specs[surface].required_paths:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"surface": surface, "path": relative}) + "\n")
    override = root / "data/vllm/ci/parity_key_overrides.json"
    if historical:
        override.write_text('{"old runtime title":"old source identity"}\n')
    state_path = _write_attested_split_fallback_state(
        root, ("ci_core", "ci_analytics"), specs,
    )
    payload = json.loads(state_path.read_text())
    payload["surface_contract_version"] = (
        audit_module.PRE_PARITY_OVERRIDES_SURFACE_CONTRACT_VERSION
        if historical else audit_module.SURFACE_CONTRACT_VERSION
    )
    state_path.write_text(json.dumps(payload))
    return state_path, override


def test_v7_fallback_verifies_retired_parity_override_without_changing_clocks_or_bytes(tmp_path):
    state_path, override = _write_parity_override_fallback_fixture(tmp_path, historical=True)
    before_state = state_path.read_bytes()
    before_override = override.read_bytes()
    payload = json.loads(before_state)
    assert payload["surface_contract_version"] == 7
    assert "data/vllm/ci/parity_key_overrides.json" in payload["restored_manifest"]["ci_core"]
    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset({"ci_core", "ci_analytics"})
    assert audit.report.errors == []
    assert state_path.read_bytes() == before_state
    assert override.read_bytes() == before_override


@pytest.mark.parametrize("mutation", ["tampered", "missing", "missing-proof", "missing-restored-path", "wrong-size", "expired"])
def test_v7_fallback_rejects_invalid_retired_override_proof_before_retirement(tmp_path, mutation):
    state_path, override = _write_parity_override_fallback_fixture(tmp_path, historical=True)
    payload = json.loads(state_path.read_text())
    relative = "data/vllm/ci/parity_key_overrides.json"
    expected_code = "publication-fallback-manifest-mismatch"
    if mutation == "tampered":
        override.write_text('{"old runtime title":"tampered source identity"}\n')
    elif mutation == "missing":
        override.unlink()
    elif mutation == "missing-proof":
        del payload["restored_manifest"]["ci_core"][relative]
    elif mutation == "missing-restored-path":
        payload["restored_paths"]["ci_core"].remove(relative)
    elif mutation == "wrong-size":
        payload["restored_manifest"]["ci_core"][relative]["bytes"] += 1
    else:
        expired = (datetime.now(timezone.utc) - timedelta(hours=37)).isoformat()
        payload["fallback_since"]["ci_core"] = expired
        payload["degraded_since"]["ci_core"] = expired
        expected_code = "publication-fallback-expired"
    state_path.write_text(json.dumps(payload))
    before = state_path.read_bytes()
    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert expected_code in {finding.code for finding in audit.report.errors}
    assert state_path.read_bytes() == before


def test_current_fallback_inventory_excludes_retired_parity_override(tmp_path):
    state_path, override = _write_parity_override_fallback_fixture(tmp_path, historical=False)
    payload = json.loads(state_path.read_text())
    relative = override.relative_to(tmp_path).as_posix()
    assert payload["surface_contract_version"] == 9
    assert not override.exists()
    assert relative not in payload["restored_manifest"]["ci_core"]
    audit = DashboardAudit(tmp_path, publication_state_path=state_path)
    assert audit.fallback_surfaces() == frozenset({"ci_core", "ci_analytics"})
    assert audit.report.errors == []

    # A current proof cannot re-admit a retired v7 artifact as current ownership.
    override.write_text('{}\n')
    payload["restored_manifest"]["ci_core"][relative] = _manifest_descriptor(override)
    payload["restored_paths"]["ci_core"].append(relative)
    payload["restored_paths"]["ci_core"].sort()
    state_path.write_text(json.dumps(payload))
    rejected = DashboardAudit(tmp_path, publication_state_path=state_path)
    assert rejected.fallback_surfaces() == frozenset()
    assert "publication-fallback-manifest-mismatch" in {finding.code for finding in rejected.report.errors}


@pytest.mark.parametrize("invalid_contract", [5.0, True, "5"])
def test_schema_v2_rejects_non_integer_surface_contract(
    tmp_path,
    invalid_contract,
):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 2,
            "surface_contract_version": invalid_contract,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "current",
            "degraded_surfaces": [],
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": [],
            "degraded_since": {},
            "fallback_since": {},
            "fallback_max_age_hours": 36,
            "restored_manifest": {},
            "restored_paths": {},
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert [finding.code for finding in audit.report.errors] == [
        "publication-state-invalid"
    ]
    assert "invalid surface contract" in audit.report.errors[0].message


def test_pre_queue_split_schema_v2_manifest_is_verified_then_partitioned(
    tmp_path,
):
    state_path, _paths = _write_pre_queue_split_fallback_state(tmp_path)

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset({
        "queue",
        "queue_capacity",
        "queue_omni",
        "queue_workload",
    })
    assert audit.report.errors == []


def test_pre_queue_split_schema_v2_manifest_is_hash_verified_before_partition(
    tmp_path,
):
    state_path, paths = _write_pre_queue_split_fallback_state(tmp_path)
    paths["data/vllm/ci/workload_mapping.json"].write_text(
        '{"selection":"tampered"}\n'
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert "publication-fallback-manifest-mismatch" in {
        finding.code for finding in audit.report.errors
    }


def test_pre_queue_split_schema_v2_inherits_fallback_clock_for_every_child(
    tmp_path,
):
    expired = (datetime.now(timezone.utc) - timedelta(hours=37)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    state_path, _paths = _write_pre_queue_split_fallback_state(
        tmp_path,
        fallback_since=expired,
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    expired_findings = [
        finding
        for finding in audit.report.errors
        if finding.code == "publication-fallback-expired"
    ]
    assert {finding.context["surface"] for finding in expired_findings} == {
        "queue",
        "queue_capacity",
        "queue_omni",
        "queue_workload",
    }


def test_pre_analytics_and_pre_queue_split_fallbacks_migrate_sequentially(
    tmp_path,
):
    manifests = {}
    for surface, spec in (
        ("ci_core", PRE_ANALYTICS_CI_CORE_SURFACE_SPEC),
        ("ci_gating", PRE_ANALYTICS_CI_GATING_SURFACE_SPEC),
        ("queue", PRE_QUEUE_SPLIT_SURFACE_SPEC),
    ):
        entries = {}
        for relative in spec.required_paths:
            path = tmp_path / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"selection": "legacy-combined", "path": relative})
                + "\n"
            )
            entries[relative] = _manifest_descriptor(path)
        manifests[surface] = entries
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 2,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["ci_core", "ci_gating", "queue"],
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": ["ci_core", "ci_gating", "queue"],
            "degraded_since": {
                surface: now for surface in manifests
            },
            "fallback_since": {
                surface: now for surface in manifests
            },
            "fallback_max_age_hours": 36,
            "restored_manifest": manifests,
            "restored_paths": {
                surface: sorted(entries)
                for surface, entries in manifests.items()
            },
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset({
        "ci_analytics",
        "ci_core",
        "queue",
        "queue_capacity",
        "queue_omni",
        "queue_workload",
    })
    assert audit.report.errors == []


def test_active_queue_split_schema_v2_fallback_is_not_re_expanded(tmp_path):
    workload = tmp_path / "data/vllm/ci/workload_mapping.json"
    workload.parent.mkdir(parents=True)
    workload.write_text('{"selection":"v5-workload-fallback"}\n')
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 2,
            "surface_contract_version": audit_module.SURFACE_CONTRACT_VERSION,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["queue_workload"],
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": ["queue_workload"],
            "degraded_since": {"queue_workload": now},
            "fallback_since": {"queue_workload": now},
            "fallback_max_age_hours": 36,
            "restored_manifest": {
                "queue_workload": {
                    "data/vllm/ci/workload_mapping.json": (
                        _manifest_descriptor(workload)
                    ),
                },
            },
            "restored_paths": {
                "queue_workload": ["data/vllm/ci/workload_mapping.json"],
            },
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset({"queue_workload"})
    assert audit.report.errors == []


def test_pre_analytics_schema_v2_manifest_is_verified_then_split(tmp_path):
    manifests = {}
    for surface, spec in (
        ("ci_core", PRE_ANALYTICS_CI_CORE_SURFACE_SPEC),
        ("ci_gating", PRE_ANALYTICS_CI_GATING_SURFACE_SPEC),
    ):
        entries = {}
        for relative in spec.required_paths:
            path = tmp_path / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"surface": surface, "path": relative}) + "\n")
            entries[relative] = _manifest_descriptor(path)
        manifests[surface] = entries
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 2,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["ci_core", "ci_gating"],
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": ["ci_core", "ci_gating"],
            "degraded_since": {"ci_core": now, "ci_gating": now},
            "fallback_since": {"ci_core": now, "ci_gating": now},
            "fallback_max_age_hours": 36,
            "restored_manifest": manifests,
            "restored_paths": {
                surface: sorted(entries)
                for surface, entries in manifests.items()
            },
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset(
        {"ci_core", "ci_analytics"}
    )
    assert audit.report.errors == []


def test_pre_analytics_gating_only_schema_v2_uses_clean_head_nightly(tmp_path):
    state_path, _nightly = _write_pre_analytics_gating_only_repo(tmp_path)

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert audit.report.errors == []


@pytest.mark.parametrize("mutation", ["modified", "missing"])
def test_pre_analytics_gating_only_schema_v2_rejects_unproven_nightly(
    tmp_path,
    mutation,
):
    state_path, nightly = _write_pre_analytics_gating_only_repo(tmp_path)
    if mutation == "modified":
        nightly.write_text('{"selection":"modified"}\n')
    else:
        nightly.unlink()

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert "publication-fallback-manifest-mismatch" in {
        finding.code for finding in audit.report.errors
    }


def test_pre_analytics_schema_v2_rejects_unclosed_core_dependency(tmp_path):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 2,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["ci_core"],
            "fresh_degraded_surfaces": [],
            "fallback_surfaces": ["ci_core"],
            "degraded_since": {"ci_core": now},
            "fallback_since": {"ci_core": now},
            "fallback_max_age_hours": 36,
            "restored_manifest": {"ci_core": {}},
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert [finding.code for finding in audit.report.errors] == [
        "publication-state-invalid"
    ]


def test_schema_v1_fallback_state_remains_supported(tmp_path, monkeypatch):
    source = tmp_path / "data/source.json"
    source.parent.mkdir(parents=True)
    source.write_text("{}\n")
    monkeypatch.setattr(
        audit_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/source.json",))},
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = _write_publication_state(
        tmp_path,
        {
            "schema_version": 1,
            "generated_at": now,
            "baseline_ref": "0" * 40,
            "mode": "fallback",
            "degraded_surfaces": ["ci"],
            "degraded_since": {"ci": now},
            "fallback_max_age_hours": 36,
            "restored_manifest": {
                "ci": {"data/source.json": _manifest_descriptor(source)}
            },
        },
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset({"ci"})
    assert audit.report.errors == []


def test_publication_budget_rejects_an_oversized_file(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "data/public.json").write_text("{}")
    (tmp_path / "config/public_data_manifest.json").write_text(json.dumps({
        "required_files": ["public.json"],
        "optional_files": [],
        "optional_globs": [],
    }))
    monkeypatch.setattr(audit_module, "PUBLIC_FILE_WARN_BYTES", 1)
    monkeypatch.setattr(audit_module, "PUBLIC_FILE_HARD_BYTES", 1)
    monkeypatch.setattr(audit_module, "PUBLIC_SITE_WARN_BYTES", 100)

    audit = DashboardAudit(tmp_path)
    audit.audit_publication_size()

    assert {finding.code for finding in audit.report.errors} == {
        "public-file-budget"
    }


def test_publication_budget_counts_projection_ceiling_not_private_source(tmp_path):
    config = tmp_path / "config"
    data = tmp_path / "data"
    analytics = data / "vllm/ci/analytics.json"
    config.mkdir()
    analytics.parent.mkdir(parents=True)
    (data / "public.json").write_text("{}")
    analytics.write_text("x" * 500)
    (config / "public_data_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "required_files": ["public.json"],
                "optional_files": [],
                "optional_globs": [],
                "build_inputs": ["vllm/ci/analytics.json"],
                "projected_files": [
                    {
                        "path": "vllm/ci/analytics.json",
                        "projector": "public_analytics_v1",
                        "max_bytes": 17,
                    }
                ],
            }
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_publication_size()

    metrics = audit.report.metrics["publication_size"]
    assert metrics["estimated_bytes"] == 19
    assert metrics["projected_budget_bytes"] == 17
    assert metrics["projected_files"] == {"vllm/ci/analytics.json": 17}
    assert metrics["largest_files"]["vllm/ci/analytics.json"] == 17
    assert not audit.report.errors


def test_operations_audit_rejects_cross_pipeline_links_and_trajectory(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "operations_v2.json").write_text(json.dumps({
        "schema_version": 2,
        "gating": {
            "active_target_summary": {"target_group_count": 1},
            "active_target_groups": [{
                "label": "Cross-pipeline evidence",
                "latest_amd_result": {
                    "state": "passed",
                    "source_pipeline": "amd-ci",
                    "evidence": [{
                        "source_pipeline": "amd-ci",
                        "url": "https://buildkite.com/vllm/ci/builds/10",
                    }],
                },
                "main_reliability": {
                    "source_pipeline": "ci",
                    "latest_url": "https://buildkite.com/vllm/amd-ci/builds/20",
                },
                "evidence": [{
                    "source_pipeline": "ci",
                    "url": "https://buildkite.com/vllm/amd-ci/builds/20",
                }],
            }],
        },
        "reliability": {
            "available": True,
            "source_pipeline": "ci",
            "cohort": {
                "id": "main",
                "available": True,
                "build_count": 0,
                "canonical_nightly_build_count": 0,
                "non_nightly_main_build_count": 0,
                "provenance": {"cohort": {"pipeline": "ci"}},
            },
            "denominator": {"unit": "terminal ci branch=main job observations", "observations": 0},
            "group_catalog": [],
            "flaky_candidates": [],
            "latency_rankings": {"by_p90_duration": []},
            "retry_analysis": {
                "summary": {"retry_attempt_count": 0, "failed_then_passed_recovery_count": 0},
                "retry_attempts": [],
                "failed_then_passed_recoveries": [],
            },
        },
        "amd_reliability": {"source_pipeline": "amd-ci"},
        "nightly": {
            "canonical_history": {"pipeline": "amd-ci", "builds_available": 0, "builds": []},
            "upstream_parity": {"pipeline": "ci"},
        },
        "trajectory": {
            "source_pipeline": "amd-ci",
            "pipeline_order": ["amd-ci", "ci"],
            "pipelines": [{"pipeline": "amd-ci"}, {"pipeline": "ci"}],
            "provenance": {
                "source_paths": {"build_history": "ci_health.json", "group_changes": "group_changes.json"},
                "build_history": {"source_pipeline": "amd-ci", "source_key": "amd-ci.builds"},
            },
        },
        "queue": {
            "history": [{"ts": "1"}, {"ts": "2"}],
            "provenance": {"source_paths": {"history": "queue_timeseries.jsonl"}},
        },
        "omni": {"provenance": {"source_paths": {"queue_aggregates": "queue_timeseries.jsonl"}}},
    }))

    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()
    codes = {finding.code for finding in audit.report.errors}

    assert "operations-retired-view" in codes


def test_buildkite_audit_links_require_the_exact_host_pipeline_build_and_job():
    exact_job = "https://buildkite.com/vllm/ci/builds/42/steps/canvas?jid=job-42"
    assert _buildkite_url_matches(exact_job, "ci", 42, require_job=True)
    assert not _buildkite_url_matches(
        "https://buildkite.com.evil/vllm/ci/builds/42/steps/canvas?jid=job-42",
        "ci",
        42,
        require_job=True,
    )
    assert not _buildkite_url_matches(
        "https://buildkite.com/vllm/ci/builds/42",
        "ci",
        42,
        require_job=True,
    )
    assert not _buildkite_url_matches(exact_job, "amd-ci", 42, require_job=True)
    assert not _buildkite_url_matches(exact_job, "ci", 43, require_job=True)


def test_operations_audit_handles_malformed_nested_types_without_crashing(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "operations_v2.json").write_text(json.dumps({
        "schema_version": 2,
        "gating": {
            "active_target_summary": "not-an-object",
            "active_target_groups": ["not-a-row"],
        },
        "reliability": {
            "available": True,
            "source_pipeline": "ci",
            "cohort": {"build_numbers": ["bad"]},
            "group_catalog": ["not-a-group"],
            "flaky_candidates": ["not-a-candidate"],
            "retry_analysis": {"summary": "bad", "retry_attempts": ["bad"]},
        },
        "nightly": "not-an-object",
        "trajectory": "not-an-object",
        "queue": "not-an-object",
        "omni": "not-an-object",
    }))

    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()

    assert audit.report.errors


def test_operations_audit_rejects_mixed_latest_and_retained_amd_counts(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "operations_v2.json").write_text(json.dumps({
        "schema_version": 2,
        "amd_test_health": {
            "available": True,
            "summary": {
                "build_count": 1,
                "retained_group_count": 3,
                "group_count": 3,
                "union_group_count": 3,
                "latest_group_count": 3,
                "latest_build_number": 10,
                "latest_state_counts": {
                    "passed": 1,
                    "soft": 1,
                    "hard": 0,
                    "unknown": 0,
                },
            },
            "builds": [{
                "build_number": 10,
                "observed": 2,
                "state_counts": {
                    "passed": 1,
                    "soft": 1,
                    "hard": 0,
                    "unknown": 0,
                },
            }],
            "group_catalog": [
                {"id": "current-pass", "latest_build_number": 10},
                {"id": "current-soft", "latest_build_number": 10},
                {"id": "historical-only", "latest_build_number": 9},
            ],
        },
    }))

    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()
    codes = {finding.code for finding in audit.report.errors}

    assert "operations-amd-latest-state-count" in codes
    assert "operations-amd-latest-catalog-count" in {
        finding.code for finding in audit.report.degradations
    }


def test_operations_audit_rejects_cross_build_logical_group_counts(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "operations_v2.json").write_text(json.dumps({
        "schema_version": 2,
        "amd_test_health": {
            "available": True,
            "summary": {
                "build_count": 1,
                "retained_group_count": 2,
                "group_count": 2,
                "union_group_count": 2,
                "retained_job_variant_count": 2,
                "latest_group_count": 2,
                "latest_job_variant_count": 2,
                "latest_build_number": 10,
                "latest_state_counts": {
                    "passed": 2,
                    "soft": 0,
                    "hard": 0,
                    "unknown": 0,
                },
                "latest_job_variant_state_counts": {
                    "passed": 2,
                    "soft": 0,
                    "hard": 0,
                    "unknown": 0,
                },
                "latest_test_group_counts": {
                    "available": True,
                    "build_number": 9,
                    "job_variant_build_number": 10,
                    "test_signal_build_number": 9,
                    "total": 3,
                    "passing": 3,
                    "non_passing": 1,
                    "passing_all": 2,
                    "partial": 1,
                    "pass_percentage": 100.0,
                    "source": "ci_health.amd.latest_test_signal_build",
                    "reason": None,
                },
            },
            "builds": [{
                "build_number": 10,
                "observed": 2,
                "observed_job_variants": 2,
                "state_counts": {
                    "passed": 2,
                    "soft": 0,
                    "hard": 0,
                    "unknown": 0,
                },
                "job_variant_state_counts": {
                    "passed": 2,
                    "soft": 0,
                    "hard": 0,
                    "unknown": 0,
                },
            }],
            "group_catalog": [
                {"id": "current-a", "latest_build_number": 10},
                {"id": "current-b", "latest_build_number": 10},
            ],
        },
    }))

    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()
    codes = {finding.code for finding in audit.report.errors}

    assert "operations-amd-logical-group-build-mismatch" in codes
    assert "operations-amd-logical-group-counts" in codes
    assert "operations-amd-logical-groups-exceed-job-variants" in codes


def _write_analytics_ahead_operations_fixture(tmp_path: Path) -> tuple[Path, dict]:
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    analytics_builds = [
        {
            "number": 103,
            "created_at": "2026-04-22T09:00:00Z",
            "finished_at": "2026-04-22T10:00:00Z",
            "state": "passed",
            "jobs": [],
        },
        {
            "number": 102,
            "created_at": "2026-04-21T09:00:00Z",
            "finished_at": "2026-04-21T10:00:00Z",
            "state": "passed",
            "jobs": [],
        },
    ]
    core_head = {
        "build_number": 102,
        "created_at": "2026-04-21T09:00:00Z",
        "finished_at": "2026-04-21T10:00:00Z",
        "state": "passed",
        "has_test_results": True,
    }
    analytics = {"ci": {"builds": analytics_builds}}
    health = {
        "amd": {
            "builds": [core_head],
            "latest_pipeline_build": core_head,
            "latest_test_signal_build": core_head,
        }
    }
    canonical = operations_module._nightly_pipeline(
        "ci",
        analytics["ci"],
        health["amd"],
        job_scope="amd_gpu",
    )
    (ci / "analytics.json").write_text(json.dumps(analytics))
    (ci / "ci_health.json").write_text(json.dumps(health))
    (ci / "operations_v2.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "nightly": {"canonical_history": canonical},
            }
        )
    )
    return ci, health


def test_operations_audit_accepts_proven_analytics_head_ahead_of_core(tmp_path):
    _write_analytics_ahead_operations_fixture(tmp_path)

    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()

    assert "operations-latest-nightly" not in {
        finding.code for finding in audit.report.errors
    }
    assert "operations-latest-nightly-ahead" in {
        finding.code for finding in audit.report.warnings
    }


def test_operations_audit_rejects_unproven_analytics_head_alignment(tmp_path):
    ci, health = _write_analytics_ahead_operations_fixture(tmp_path)
    health["amd"]["latest_pipeline_build"]["build_number"] = 101
    (ci / "ci_health.json").write_text(json.dumps(health))

    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()

    assert "operations-latest-nightly" in {
        finding.code for finding in audit.report.errors
    }


def test_operations_audit_reconciles_identity_families_independently(
    tmp_path,
):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "ci_health.json").write_text("{}")
    (ci / "operations_v2.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "definition_parity": {
                    "source": {"commit_sha": "a" * 40},
                    "summary": {
                        "matched": 2,
                        "direct_matches": 2,
                        "inline_mirror_variants": 0,
                        "additional_variants": 0,
                        "covered": 2,
                        "amd_only": 2,
                        "nvidia_only": 0,
                        "mirrors": 0,
                        "command_twins": 0,
                        "inline_mirror_variant_kinds": {
                            "effective_command_duplicate": 0,
                            "same_hardware_command_variant": 0,
                            "hardware_variant": 0,
                        },
                        "total_amd_steps": 4,
                        "raw_amd_steps": 4,
                        "total_nvidia_steps": 2,
                        # The rows below publish three families. Deliberately corrupt
                        # only this family-layer count while keeping node and physical
                        # definition conservation valid.
                        "amd_identity_families": 4,
                        "covered_identity_families": 2,
                        "amd_only_identity_families": 1,
                        "partially_covered_identity_families": 1,
                        "identity_family_replica_rows": 1,
                        "identity_family_coverage_rate_pct": 66.7,
                    },
                    "matches": [
                        {
                            "amd_definition_id": "amd#1",
                            "amd_member_definition_ids": ["amd#1"],
                            "amd_identity_family_key": "family-a",
                            "nvidia_definition_id": "nvidia#1",
                            "match_method": "identity",
                        },
                        {
                            "amd_definition_id": "amd#2",
                            "amd_member_definition_ids": ["amd#2"],
                            "amd_identity_family_key": "family-b",
                            "nvidia_definition_id": "nvidia#2",
                            "match_method": "identity",
                        },
                    ],
                    "inline_mirror_variants": [],
                    "additional_variants": [],
                    "amd_only": [
                        {
                            "definition_id": "amd#3",
                            "member_definition_ids": ["amd#3"],
                            "amd_identity_family_key": "family-b",
                        },
                        {
                            "definition_id": "amd#4",
                            "member_definition_ids": ["amd#4"],
                            "amd_identity_family_key": "family-c",
                        },
                    ],
                    "nvidia_only": [],
                    "mirrors": [],
                },
            }
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()
    codes = {finding.code for finding in audit.report.errors}

    assert "definition-parity-identity-family-count" in {
        finding.code for finding in audit.report.degradations
    }
    assert "definition-parity-amd-logical-conservation" not in codes
    assert "definition-parity-amd-physical-conservation" not in codes


def test_operations_audit_rejects_file_mtime_as_source_freshness(
    tmp_path, monkeypatch
):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "operations_v2.json").write_text(json.dumps({
        "schema_version": 2,
        "generated_at": "2026-07-27T12:00:00Z",
        "sources": {
            "analytics": {
                "path": "analytics.json",
                "timestamp": "2026-07-27T11:00:00Z",
                "timestamp_source": "file_mtime",
            }
        },
    }))
    monkeypatch.setattr(
        audit_module,
        "OPERATIONS_FRESH_SOURCE_KEYS",
        frozenset({"analytics"}),
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()

    assert "operations-source-provenance" in {
        finding.code for finding in audit.report.errors
    }


def test_dashboard_audit_allows_in_progress_hardware_count_drift(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)

    (ci / "analytics.json").write_text(
        json.dumps({"amd-ci": {"builds": [{"number": 123}]}})
    )
    (ci / "ci_health.json").write_text(
        json.dumps(
            {
                "amd": {
                    "latest_build": {
                        "build_number": 123,
                        "by_hardware": {"mi300": {"groups": 1}},
                    }
                }
            }
        )
    )
    (ci / "parity_report.json").write_text(
        json.dumps(
            {
                "job_groups": [
                    {
                        "name": "passing",
                        "hardware": ["mi300"],
                        "amd": {"total": 1},
                        "hw_failures": {},
                    },
                    {
                        "name": "waiting",
                        "hardware": ["mi300"],
                        "amd": {"total": 1},
                        "hw_failures": {"mi300": 1},
                    },
                ]
            }
        )
    )
    (ci / "amd_test_matrix.json").write_text(
        json.dumps(
            {
                "source": {"latest_build_number": 123, "pipeline": "ci", "definition_source": "main_ci_inline_and_native_amd", "job_scope": "amd_gpu", "hardware_scope": "amd_mi_gpu", "commit_sha": "a" * 40, "runtime_source_commit_sha": "a" * 40},
                "summary": {
                    "unique_groups": 2,
                    "architecture_count": 1,
                    "hardware_cells": 2,
                    "latest_matched_cells": 2,
                    "passing_cells": 1,
                    "failing_cells": 0,
                    "waiting_cells": 1,
                    "unknown_cells": 0,
                    "fully_shared_groups": 2,
                    "single_arch_groups": 2,
                    "multi_variant_cells": 0,
                },
                "architectures": [
                    {"id": "mi300", "label": "MI300", "group_count": 2, "nightly_match_count": 2}
                ],
                "rows": [
                    {
                        "title": "passing",
                        "coverage_count": 1,
                        "nightly_coverage_count": 1,
                        "cells": {"mi300": {"exists": True, "latest_matched": True, "latest_state": "passed"}},
                    },
                    {
                        "title": "waiting",
                        "coverage_count": 1,
                        "nightly_coverage_count": 1,
                        "cells": {"mi300": {"exists": True, "latest_matched": True, "latest_state": "running"}},
                    },
                ],
            }
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_amd_matrix()
    assert not audit.report.errors
    warning_codes = {finding.code for finding in audit.report.warnings}
    assert "matrix-health-hardware-count-in-progress" in warning_codes




def test_dashboard_audit_rejects_one_group_cross_view_hardware_drift(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)

    (ci / "analytics.json").write_text(
        json.dumps({"amd-ci": {"builds": [{"number": 123}]}})
    )
    (ci / "ci_health.json").write_text(
        json.dumps(
            {
                "amd": {
                    "latest_build": {
                        "build_number": 123,
                        "by_hardware": {"mi300": {"groups": 2}},
                    }
                }
            }
        )
    )
    (ci / "parity_report.json").write_text(
        json.dumps(
            {
                "job_groups": [
                    {
                        "name": "passing",
                        "hardware": ["mi300"],
                        "amd": {"total": 1},
                        "hw_failures": {},
                    },
                    {
                        "name": "extra normalized label",
                        "hardware": ["mi300"],
                        "amd": {"total": 1},
                        "hw_failures": {"mi300": 1},
                    },
                ]
            }
        )
    )
    (ci / "amd_test_matrix.json").write_text(
        json.dumps(
            {
                "source": {"latest_build_number": 123, "pipeline": "ci", "definition_source": "main_ci_inline_and_native_amd", "job_scope": "amd_gpu", "hardware_scope": "amd_mi_gpu", "commit_sha": "a" * 40, "runtime_source_commit_sha": "a" * 40},
                "summary": {
                    "unique_groups": 1,
                    "architecture_count": 1,
                    "hardware_cells": 1,
                    "latest_matched_cells": 1,
                    "passing_cells": 1,
                    "failing_cells": 0,
                    "waiting_cells": 0,
                    "unknown_cells": 0,
                    "fully_shared_groups": 1,
                    "single_arch_groups": 1,
                    "multi_variant_cells": 0,
                },
                "architectures": [
                    {"id": "mi300", "label": "MI300", "group_count": 1, "nightly_match_count": 1}
                ],
                "rows": [
                    {
                        "title": "passing",
                        "coverage_count": 1,
                        "nightly_coverage_count": 1,
                        "cells": {"mi300": {"exists": True, "latest_matched": True, "latest_state": "passed"}},
                    }
                ],
            }
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_amd_matrix()
    # Two upstream-derived views disagree: publish fresh, flagged as degraded.
    assert "matrix-health-hardware-count" in {
        finding.code for finding in audit.report.degradations
    }
    assert "matrix-health-hardware-count" not in {
        finding.code for finding in audit.report.errors
    }




def test_dashboard_audit_compares_health_with_observed_matrix_cells(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)

    (ci / "analytics.json").write_text(
        json.dumps({"amd-ci": {"builds": [{"number": 123}]}})
    )
    (ci / "ci_health.json").write_text(
        json.dumps(
            {
                "amd": {
                    "latest_build": {
                        "build_number": 123,
                        "by_hardware": {"mi300": {"groups": 1}},
                    }
                }
            }
        )
    )
    (ci / "parity_report.json").write_text(
        json.dumps(
            {
                "job_groups": [
                    {
                        "name": "observed",
                        "hardware": ["mi300"],
                        "amd": {"total": 1},
                        "hw_failures": {},
                    },
                    {
                        "name": "configured only",
                        "hardware": ["mi300"],
                        "amd": {"total": 0},
                        "hw_failures": {},
                    },
                ]
            }
        )
    )
    (ci / "amd_test_matrix.json").write_text(
        json.dumps(
            {
                "source": {"latest_build_number": 123, "pipeline": "ci", "definition_source": "main_ci_inline_and_native_amd", "job_scope": "amd_gpu", "hardware_scope": "amd_mi_gpu", "commit_sha": "a" * 40, "runtime_source_commit_sha": "a" * 40},
                "summary": {
                    "unique_groups": 2,
                    "architecture_count": 1,
                    "hardware_cells": 2,
                    "latest_matched_cells": 1,
                    "passing_cells": 1,
                    "failing_cells": 0,
                    "waiting_cells": 0,
                    "unknown_cells": 1,
                    "fully_shared_groups": 2,
                    "single_arch_groups": 2,
                    "multi_variant_cells": 0,
                },
                "architectures": [
                    {
                        "id": "mi300",
                        "label": "MI300",
                        "group_count": 2,
                        "nightly_match_count": 1,
                    }
                ],
                "rows": [
                    {
                        "title": "observed",
                        "coverage_count": 1,
                        "nightly_coverage_count": 1,
                        "cells": {
                            "mi300": {
                                "exists": True,
                                "latest_matched": True,
                                "latest_state": "passed",
                            }
                        },
                    },
                    {
                        "title": "configured only",
                        "coverage_count": 1,
                        "nightly_coverage_count": 0,
                        "cells": {
                            "mi300": {
                                "exists": True,
                                "latest_matched": False,
                                "latest_state": "unknown",
                            }
                        },
                    },
                ],
            }
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_amd_matrix()
    assert not audit.report.errors
    assert not {
        finding.code
        for finding in audit.report.warnings
        if finding.code.startswith("matrix-health-hardware-count")
    }


def test_hourly_workflow_orders_live_audit_and_enforcement(tmp_path):
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    ordered_steps = [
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
    hourly = workflows / "hourly-master.yml"
    hourly.write_text("\n".join(ordered_steps))

    valid = DashboardAudit(tmp_path)
    valid.audit_workflows()

    assert not {
        finding.code
        for finding in valid.report.errors
        if finding.code.startswith("workflow-hourly-step-")
    }

    reordered = ordered_steps.copy()
    test_idx = reordered.index("name: Live publication audit")
    enforce_idx = reordered.index("name: Enforce publication validation results")
    reordered[test_idx], reordered[enforce_idx] = (
        reordered[enforce_idx],
        reordered[test_idx],
    )
    hourly.write_text("\n".join(reordered))

    invalid = DashboardAudit(tmp_path)
    invalid.audit_workflows()

    assert "workflow-hourly-step-order" in {
        finding.code for finding in invalid.report.errors
    }


def test_actual_workflow_audit_accepts_current_producers_without_retired_expectations():
    audit = DashboardAudit(ROOT)
    audit.audit_workflows()
    assert not audit.report.errors


@pytest.mark.parametrize("step", [
    "Refresh current main CI parity", "Validate current CI core before analytics",
])
def test_actual_workflow_audit_requires_current_source_stages(tmp_path, step):
    hourly = tmp_path / ".github/workflows/hourly-master.yml"
    hourly.parent.mkdir(parents=True)
    hourly.write_text((ROOT / ".github/workflows/hourly-master.yml").read_text().replace(
        "name: " + step, "name: Removed source stage", 1,
    ))
    audit = DashboardAudit(tmp_path)
    audit.audit_workflows()
    assert any(finding.code == "workflow-hourly-step-missing" and step in finding.message
               for finding in audit.report.errors)


@pytest.mark.parametrize("step", [
    "Save resumable CI backfill checkpoint",
    "Collect AMD test matrix",
    "Refresh current main CI parity",
    "Validate current CI core before analytics",
])
def test_actual_workflow_audit_rejects_core_validation_moved_after_analytics(tmp_path, step):
    hourly = tmp_path / ".github/workflows/hourly-master.yml"
    hourly.parent.mkdir(parents=True)
    text = (ROOT / ".github/workflows/hourly-master.yml").read_text()
    text = text.replace("name: " + step, "name: Temporary ordering marker", 1)
    text = text.replace("name: Collect CI analytics", "name: " + step, 1)
    text = text.replace("name: Temporary ordering marker", "name: Collect CI analytics", 1)
    hourly.write_text(text)
    audit = DashboardAudit(tmp_path)
    audit.audit_workflows()
    assert "workflow-hourly-step-order" in {finding.code for finding in audit.report.errors}


@pytest.mark.parametrize("producer", [
    "collect_gating_targets", "collect_gating_target_candidates",
    "collect_gating_proposals", "collect_group_changes", "collect_hotness",
])
def test_workflow_audit_rejects_reintroduced_retired_producers(tmp_path, producer):
    hourly = tmp_path / ".github/workflows/hourly-master.yml"
    hourly.parent.mkdir(parents=True)
    hourly.write_text((ROOT / ".github/workflows/hourly-master.yml").read_text()
                      + f"\n      - run: python scripts/vllm/{producer}.py\n")
    audit = DashboardAudit(tmp_path)
    audit.audit_workflows()
    assert any(finding.code == "workflow-retired-producer" and producer in finding.message
               for finding in audit.report.errors)


def test_workflow_audit_accepts_state_pinned_cache_busting_interpreter(tmp_path):
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    (workflows / "deploy-pages.yml").write_text(
        "\n".join(
            (
                "concurrency:",
                "  group: gh-pages-deploy",
                "  cancel-in-progress: false",
                "uses: peaceiris/actions-gh-pages@" + "a" * 40,
                'run: "$CANDIDATE_PYTHON" scripts/build_site.py --cache-bust-index',
            )
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_workflows()

    assert "workflow-cache-bust" not in {
        finding.code for finding in audit.report.errors
    }


def test_workflow_audit_enforces_one_way_analytics_projection(tmp_path):
    for relative in (
        ".github/workflows/hourly-master.yml",
        "config/public_data_manifest.json",
        "scripts/build_site.py",
    ):
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text((ROOT / relative).read_text())

    valid = DashboardAudit(tmp_path)
    valid.audit_workflows()
    projection_codes = {
        "workflow-public-analytics-feedback",
        "workflow-public-analytics-boundary",
        "private-analytics-lineage",
        "public-analytics-projection",
        "public-analytics-materialization",
    }
    assert not projection_codes & {
        finding.code for finding in valid.report.errors
    }

    hourly = tmp_path / ".github/workflows/hourly-master.yml"
    hourly_text = hourly.read_text()
    state_restore_index = hourly_text.index("Restore validated dashboard state")
    state_restore_tail = hourly_text[state_restore_index:]
    hourly.write_text(
        hourly_text[:state_restore_index]
        + state_restore_tail.replace(
            "set -euo pipefail",
            """set -euo pipefail
          git show origin/gh-pages:data/vllm/ci/analytics.json \\
            > data/vllm/ci/analytics.json""",
            1,
        )
    )
    feedback = DashboardAudit(tmp_path)
    feedback.audit_workflows()
    assert "workflow-public-analytics-feedback" in {
        finding.code for finding in feedback.report.errors
    }

    manifest_path = tmp_path / "config/public_data_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["projected_files"] = []
    manifest_path.write_text(json.dumps(manifest))
    missing_projection = DashboardAudit(tmp_path)
    missing_projection.audit_workflows()
    assert "public-analytics-projection" in {
        finding.code for finding in missing_projection.report.errors
    }

    build_site = tmp_path / "scripts/build_site.py"
    build_site.write_text(
        build_site.read_text().replace(
            "PUBLIC_ANALYTICS_PROJECTOR_ID: compact_public_analytics_json",
            "PUBLIC_ANALYTICS_PROJECTOR_ID: object",
            1,
        )
    )
    broken_materialization = DashboardAudit(tmp_path)
    broken_materialization.audit_workflows()
    assert "public-analytics-materialization" in {
        finding.code for finding in broken_materialization.report.errors
    }


def test_workflow_audit_enforces_private_analytics_cache_boundary(tmp_path):
    for relative in (
        ".github/workflows/hourly-master.yml",
        ".gitignore",
        "config/public_data_manifest.json",
        "scripts/build_site.py",
    ):
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text((ROOT / relative).read_text())

    cache_codes = {
        "workflow-private-analytics-cache-order",
        "workflow-private-analytics-cache-key",
        "workflow-private-analytics-cache-restore",
        "workflow-private-analytics-cache-save",
        "workflow-private-analytics-cache-boundary",
        "workflow-private-analytics-cache-feedback",
        "workflow-private-analytics-cache-staging",
        "private-analytics-cache-ignore",
        "private-analytics-cache-publication",
    }
    valid = DashboardAudit(tmp_path)
    valid.audit_workflows()
    assert not cache_codes & {finding.code for finding in valid.report.errors}

    hourly = tmp_path / ".github/workflows/hourly-master.yml"
    hourly_text = hourly.read_text()
    analytics_key_index = hourly_text.index("Prepare private analytics cache key")
    hourly.write_text(
        hourly_text[:analytics_key_index]
        + hourly_text[analytics_key_index:].replace(
            "CACHE_DAY=$(date -u +%Y-%m-%d)",
            "CACHE_DAY=$(date +%Y-%m-%d)",
            1,
        )
    )
    bad_key = DashboardAudit(tmp_path)
    bad_key.audit_workflows()
    assert "workflow-private-analytics-cache-key" in {
        finding.code for finding in bad_key.report.errors
    }

    hourly_text = hourly.read_text()
    state_restore_index = hourly_text.index("Restore validated dashboard state")
    state_restore_tail = hourly_text[state_restore_index:]
    hourly.write_text(
        hourly_text[:state_restore_index]
        + state_restore_tail.replace(
            "set -euo pipefail",
            """set -euo pipefail
          git show \"$CURRENT_STATE_SHA:data/vllm/ci/.cache/analytics-builds-v1/amd-ci.json\" \\
            > data/vllm/ci/.cache/analytics-builds-v1/amd-ci.json""",
            1,
        )
    )
    feedback = DashboardAudit(tmp_path)
    feedback.audit_workflows()
    assert "workflow-private-analytics-cache-feedback" in {
        finding.code for finding in feedback.report.errors
    }

    hourly.write_text(
        hourly.read_text().replace(
            "git add -A -- data/ dashboards/ README.md",
            "git add -f -- data/ dashboards/ README.md",
            1,
        )
    )
    staged = DashboardAudit(tmp_path)
    staged.audit_workflows()
    assert "workflow-private-analytics-cache-staging" in {
        finding.code for finding in staged.report.errors
    }

    gitignore = tmp_path / ".gitignore"
    gitignore.write_text(
        gitignore.read_text().replace("data/vllm/ci/.cache/", "", 1)
    )
    unignored = DashboardAudit(tmp_path)
    unignored.audit_workflows()
    assert "private-analytics-cache-ignore" in {
        finding.code for finding in unignored.report.errors
    }

    manifest_path = tmp_path / "config/public_data_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["build_inputs"].append("vllm/ci/.cache/analytics-builds-v1")
    manifest_path.write_text(json.dumps(manifest))
    exposed = DashboardAudit(tmp_path)
    exposed.audit_workflows()
    assert "private-analytics-cache-publication" in {
        finding.code for finding in exposed.report.errors
    }


def test_test_result_retention_audit_rejects_cross_generation_marker(
    tmp_path: Path,
) -> None:
    from vllm.ci import reporter

    results = tmp_path / "data/vllm/ci/test_results"
    results.mkdir(parents=True)
    (results / "2026-08-31_amd.jsonl").write_text('{"row":1}\n')
    reporter.prune_old_results(results, max_days=365)
    marker_path = results / reporter.TEST_RESULT_RETENTION_FILE
    marker = json.loads(marker_path.read_text())
    marker["retained_start"] = "2099-01-01"
    marker_path.write_text(json.dumps(marker))

    audit = DashboardAudit(tmp_path)
    audit.audit_test_result_retention()

    finding = next(
        finding
        for finding in audit.report.errors
        if finding.code == "test-result-retention-invalid"
    )
    assert finding.path == "data/vllm/ci/test_results/retention.json"


def test_bounded_publication_retention_audit_accepts_reconciled_metadata(
    tmp_path: Path,
) -> None:
    path = tmp_path / "data/vllm/ci/config_parity.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "publication_retention": {
            "max_bytes": 10_000,
            "complete_relative_to_source": False,
            "changes": {
                "source": 3,
                "published": 2,
                "omitted": 1,
                "complete": False,
            },
        },
    }))

    audit = DashboardAudit(tmp_path)
    audit.audit_bounded_publication_retention()

    assert "storage-retention-invalid" not in {
        finding.code for finding in audit.report.errors
    }


def test_bounded_publication_retention_audit_rejects_false_completeness(
    tmp_path: Path,
) -> None:
    path = tmp_path / "data/vllm/ci/config_parity.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "publication_retention": {
            "max_bytes": 10_000,
            "complete_relative_to_source": True,
            "changes": {
                "source": 3,
                "published": 2,
                "omitted": 1,
                "complete": True,
            },
        },
    }))

    audit = DashboardAudit(tmp_path)
    audit.audit_bounded_publication_retention()

    assert "storage-retention-invalid" in {
        finding.code for finding in audit.report.errors
    }


def _current_latency_fixture():
    from vllm.ci.nightly_latency import build_current_nightly_latency

    clock = datetime(2026, 10, 8, 20, tzinfo=timezone.utc)
    builds = []
    for offset in range(6):
        created = clock - timedelta(days=offset, hours=2)
        number = 600 - offset
        url = f"https://buildkite.com/vllm/ci/builds/{number}"
        jobs = []
        for side, queue, label, duration in (
            ("amd", "amd_mi355_dpx", ":amd: (MI355 DPX) Shared workload", 10 + offset),
            ("cuda", "gpu_1", ":nvidia: (H100) Shared workload", 5 + offset),
        ):
            job_id = f"00000000-0000-4000-8000-{number:010d}{1 if side == 'amd' else 2:02d}"
            started = created + timedelta(minutes=5)
            jobs.append(
                {
                    "job_id": job_id,
                    "url": f"{url}#{job_id}",
                    "q": queue,
                    "raw_name": label,
                    "name": "Shared workload",
                    "state": "passed",
                    "started_at": started.isoformat(),
                    "finished_at": (started + timedelta(minutes=duration)).isoformat(),
                }
            )
        builds.append(
            {
                "number": number,
                "web_url": url,
                "branch": "main",
                "state": "passed",
                "message": "Full CI run - nightly",
                "created_at": created.isoformat(),
                "finished_at": (created + timedelta(hours=1)).isoformat(),
                "jobs": jobs,
            }
        )
    return build_current_nightly_latency(
        builds, generated_at=clock.isoformat(), source_available=True
    )


def test_current_latency_audit_reconstructs_one_global_five_nightly_cohort(tmp_path):
    latency = _current_latency_fixture()
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(latency, "fixture.json")
    assert not audit.report.errors
    assert [row["number"] for row in latency["cohort"]["nightlies"]] == [600, 599, 598, 597, 596]
    assert latency["rows"][0]["amd"]["median_duration_mins"] == 12
    assert set(latency["rows"][0]) == {"id", "label", "amd"}


@pytest.mark.parametrize(
    "tamper,expected",
    [
        (lambda p: p.update(source_pipeline="amd-ci"), "latency-source-contract"),
        (lambda p: p["cohort"]["nightlies"].reverse(), "latency-cohort-order"),
        (
            lambda p: p["rows"][0]["amd"]["samples"][0].update(build_number=595),
            "latency-sample-cohort",
        ),
        (lambda p: p["rows"][0]["amd"].update(sample_count=6), "latency-sample-count"),
        (
            lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].update(
                url="https://buildkite.com/vllm/amd-ci/builds/600#amd-600"
            ),
            "latency-job-link",
        ),
        (
            lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].update(queue="cpu"),
            "latency-hardware-scope",
        ),
        (
            lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].update(duration_mins=600),
            "latency-job-duration",
        ),
        (
            lambda p: p["rows"][0]["amd"]["samples"][0].update(duration_mins=600),
            "latency-shard-wall",
        ),
        (lambda p: p["rows"][0]["amd"].update(median_duration_mins=99), "latency-median"),
        (lambda p: p["rows"][0].update(ratio=99), "latency-job-representation"),
        (
            lambda p: p["rows"][0]["amd"]["interval"].update(start="2020-01-01T00:00:00Z"),
            "latency-sample-interval",
        ),
        (lambda p: p.update(available=False, unavailable_reason="stale"), "latency-unavailable"),
    ],
)
def test_current_latency_audit_rejects_scope_date_link_and_statistic_drift(
    tmp_path, tamper, expected
):
    latency = _current_latency_fixture()
    tamper(latency)
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(latency, "fixture.json")
    assert expected in {finding.code for finding in audit.report.errors}


def test_current_latency_audit_accepts_explicit_unavailable_without_old_samples(tmp_path):
    from vllm.ci.nightly_latency import build_current_nightly_latency

    latency = build_current_nightly_latency(
        [], generated_at="2026-10-08T20:00:00Z", source_available=False
    )
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(latency, "fixture.json")
    assert not audit.report.errors


def test_unverified_nightly_source_families_degrade_analytics(tmp_path):
    from vllm.ci.nightly_latency import build_current_nightly_latency
    from vllm.collect_analytics import UNVERIFIED_FAMILY_LATENCY_REASON

    latency = build_current_nightly_latency(
        [], generated_at="2026-10-08T20:00:00Z", source_available=False,
        unavailable_reason=UNVERIFIED_FAMILY_LATENCY_REASON,
    )
    path = tmp_path / "data/vllm/ci/analytics.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"ci": {"builds": [], "current_nightly_latency": latency}}))
    audit = DashboardAudit(tmp_path)
    audit.audit_analytics()
    assert "analytics-latency-source-family-unverified" in {
        finding.code for finding in audit.report.degradations
    }


def test_current_latency_audit_rejects_an_older_global_cohort_even_when_samples_reconcile(tmp_path):
    latency = _current_latency_fixture()
    builds = [
        {**row, "branch": "main", "state": "passed", "message": "Full CI run - nightly"}
        for row in latency["cohort"]["nightlies"]
    ]
    builds.append(
        {
            "number": 601,
            "web_url": "https://buildkite.com/vllm/ci/builds/601",
            "branch": "main",
            "state": "passed",
            "message": "Full CI run - nightly",
            "created_at": "2026-10-08T19:00:00Z",
            "finished_at": "2026-10-08T19:30:00Z",
            "jobs": [{"q": "amd_mi355_1", "raw_name": ":amd: (MI355) Current workload"}],
        }
    )
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(latency, "fixture.json", source_builds=builds)
    assert "latency-global-cohort" in {finding.code for finding in audit.report.errors}


def _pinned_current_latency_fixture():
    from uuid import UUID

    from vllm.ci.nightly_latency import build_current_nightly_latency
    from vllm.ci.runtime_families import (
        IDENTITY_BASIS,
        annotate_build_source_families,
        family_catalog_from_snapshot,
    )
    from vllm.collect_analytics import summarize_pipeline_builds
    from vllm.main_ci_definitions import MainCISnapshot

    steps = [
        {"key": "mi300-lm", "label": ":amd: (MI300) LM Eval Small Models",
         "device": "mi300_1", "commands": ["pytest tests/lm_eval.py"]},
        {"key": "dpx-lm", "label": ":amd: (MI355 DPX) LM Eval Small Models",
         "device": "mi355_dpx", "num_devices": 1,
         "commands": ["pytest tests/lm_eval.py"]},
    ]
    snapshot = MainCISnapshot("a" * 40, {
        ".buildkite/ci_config.yaml": {"job_dirs": [".buildkite/test_areas"]},
        ".buildkite/test_areas/lm_eval.yaml": {"steps": steps},
    }, "", "b" * 40)
    catalog = family_catalog_from_snapshot(snapshot)
    clock = datetime(2026, 10, 8, 20, tzinfo=timezone.utc)
    builds = []
    for offset in range(5):
        number = 600 - offset
        created = clock - timedelta(days=offset, hours=2)
        url = f"https://buildkite.com/vllm/ci/builds/{number}"
        jobs = []
        for index, (step, queue, duration) in enumerate(zip(
            steps, ("amd_mi300_1", "amd_mi355_1"), (16 + offset, 12 + offset)
        )):
            job_id = str(UUID(int=number * 10 + index))
            started = created + timedelta(minutes=5)
            jobs.append({
                "id": job_id, "type": "script", "name": step["label"],
                "step": {"id": str(UUID(int=number * 100 + index)), "key": step["key"]},
                "q": queue, "state": "passed",
                "started_at": started.isoformat(),
                "finished_at": (started + timedelta(minutes=duration)).isoformat(),
            })
        build = {"number": number, "web_url": url, "branch": "main", "state": "passed",
                 "message": "Full CI run - nightly", "commit": snapshot.commit_sha,
                 "source_definition_tree_sha": snapshot.definition_tree_sha,
                 "created_at": created.isoformat(),
                 "finished_at": (created + timedelta(hours=1)).isoformat(), "jobs": jobs}
        builds.append(annotate_build_source_families(build, catalog))
    source = summarize_pipeline_builds("ci", builds)
    latency = build_current_nightly_latency(
        source, generated_at=clock.isoformat(), source_available=True,
        source_identity_basis=IDENTITY_BASIS,
    )
    return latency, source


def test_current_latency_audit_binds_distinct_families_to_original_physical_attempts(tmp_path):
    latency, builds = _pinned_current_latency_fixture()
    original = copy.deepcopy(builds)
    # A newer CPU-only nightly must not replace an eligible MI nightly.
    builds.append({**builds[0], "number": 601, "created_at": "2026-10-08T19:00:00Z",
                   "web_url": "https://buildkite.com/vllm/ci/builds/601",
                   "finished_at": "2026-10-08T19:30:00Z", "jobs": [{"q": "cpu"}]})
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(
        latency, "fixture.json", source_builds=builds, require_source_families=True
    )
    assert not audit.report.errors
    assert builds[:5] == original
    assert {row["id"] for row in latency["rows"]} == {
        "lm eval small models", "lm eval small models (1 gpus)"
    }
    dpx = next(row for row in latency["rows"] if row["id"].endswith("(1 gpus)"))
    assert dpx["amd"]["median_duration_mins"] == 14
    assert all(job["queue"] == "amd_mi355_1" for sample in dpx["amd"]["samples"] for job in sample["jobs"])


def test_current_latency_audit_rejects_cross_family_merge_with_valid_timing_math(tmp_path):
    from statistics import median

    latency, builds = _pinned_current_latency_fixture()
    first, second = latency["rows"]
    for target, extra in zip(first["amd"]["samples"], second["amd"]["samples"]):
        assert target["build_number"] == extra["build_number"]
        target["jobs"].extend(extra["jobs"])
        target["duration_mins"] = max(job["duration_mins"] for job in target["jobs"])
    first["amd"]["median_duration_mins"] = median(sample["duration_mins"] for sample in first["amd"]["samples"])
    latency["rows"] = [first]
    legacy = DashboardAudit(tmp_path)
    legacy.audit_current_nightly_latency(latency, "fixture.json", source_builds=builds)
    assert not legacy.report.errors  # Exact membership and duration math alone cannot detect this.
    strict = DashboardAudit(tmp_path)
    strict.audit_current_nightly_latency(
        latency, "fixture.json", source_builds=builds, require_source_families=True
    )
    assert {finding.code for finding in strict.report.errors} == {"latency-source-family"}


@pytest.mark.parametrize("field,value", [
    ("queue", "amd_mi300_1"), ("hardware", "mi300"),
    ("raw_name", ":amd: (MI355) Renamed workload"),
    ("step_id", "00000000-0000-4000-8000-000000999999"),
])
def test_current_latency_audit_rejects_rewritten_original_job_evidence(tmp_path, field, value):
    latency, builds = _pinned_current_latency_fixture()
    dpx = next(row for row in latency["rows"] if row["id"].endswith("(1 gpus)"))
    dpx["amd"]["samples"][0]["jobs"][0][field] = value
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(
        latency, "fixture.json", source_builds=builds, require_source_families=True
    )
    assert "latency-job-source" in {finding.code for finding in audit.report.errors}


@pytest.mark.parametrize("field", ["url", "timestamps"])
def test_current_latency_audit_rejects_equivalent_rewritten_links_or_shifted_clocks(tmp_path, field):
    latency, builds = _pinned_current_latency_fixture()
    job = latency["rows"][0]["amd"]["samples"][0]["jobs"][0]
    if field == "url":
        job["url"] = f"{builds[0]['web_url']}#{job['job_id']}"
    else:
        for key in ("started_at", "finished_at"):
            job[key] = (datetime.fromisoformat(job[key]) + timedelta(minutes=1)).isoformat()
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(
        latency, "fixture.json", source_builds=builds, require_source_families=True
    )
    assert {finding.code for finding in audit.report.errors} == {"latency-job-source"}


@pytest.mark.parametrize("tamper", [
    lambda build: build.pop("source_definition_tree_sha"),
    lambda build: build["source_family_catalog"].update(commit_sha="c" * 40),
    lambda build: build["jobs"][0].update(source_family_key="invented family"),
    lambda build: build["jobs"][0].update(step_key="unknown-key"),
])
def test_current_latency_audit_rejects_unproved_or_contradictory_private_families(tmp_path, tamper):
    latency, builds = _pinned_current_latency_fixture()
    tamper(builds[0])
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(
        latency, "fixture.json", source_builds=builds, require_source_families=True
    )
    assert "latency-source-family" in {finding.code for finding in audit.report.errors}


def test_production_latency_audit_requires_identity_marker(tmp_path):
    latency, _ = _pinned_current_latency_fixture()
    latency.pop("source_identity_basis")
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(latency, "fixture.json", require_source_families=True)
    assert "latency-source-family" in {finding.code for finding in audit.report.errors}


def _current_parity_fixture():
    from vllm.build_test_group_parity import build_payload
    from vllm.main_ci_definitions import MainCISnapshot

    snapshot = MainCISnapshot(
        "a" * 40,
        {
            ".buildkite/ci_config.yaml": {"job_dirs": [".buildkite/test_areas"]},
            ".buildkite/test_areas/example.yaml": {
                "group": "Example",
                "steps": [
                    {
                        "key": "required",
                        "label": ":nvidia: (H100) Required",
                        "device": "h100",
                        "commands": ["pytest tests/a"],
                        "mirror": {"amd": {"label": ":amd: (MI355) Required", "device": "mi355"}},
                    },
                    {
                        "key": "optional",
                        "label": ":nvidia: (H100) Optional",
                        "device": "h100",
                        "commands": ["pytest tests/b"],
                        "mirror": {
                            "amd": {
                                "label": ":amd: (MI355) Optional",
                                "device": "mi355",
                                "optional": True,
                            }
                        },
                    },
                    {"key": "missing", "label": ":nvidia: (H100) Missing", "device": "h100"},
                    {
                        "key": "metadata",
                        "label": ":nvidia: (H100) Metadata",
                        "device": "h100",
                        "no_gpu": True,
                        "mirror": {"amd": {"label": ":amd: (MI250) Metadata", "device": "mi250_1"}},
                    },
                    {"key": "native", "label": ":amd: (MI355) Native", "device": "mi355_4"},
                ],
            },
        },
        "2026-10-08T20:00:00Z",
    )
    return build_payload(
        {"schema_version": 4, "pipeline": "ci", "not_applicable": []}, snapshot=snapshot
    )


def _mirror_row(payload, key):
    return next(
        row
        for row in payload["mirror_inventory"]["rows"]
        if row["definition_id"].endswith(f"#{key}")
    )


def test_current_source_parity_audit_distinguishes_configured_coverage_from_required_flags(
    tmp_path,
):
    payload = _current_parity_fixture()
    audit = DashboardAudit(tmp_path)
    audit.audit_current_source_parity(payload, "fixture.json")
    assert not audit.report.errors
    assert payload["summary"]["main_applicable_rate_pct"] == 66.7
    assert payload["summary"]["main_required_rate_pct"] == 33.3
    assert payload["mirror_inventory"]["summary"]["by_kind"] == {
        "gpu_mirror": 2,
        "cpu_mirror": 1,
        "native": 1,
    }


@pytest.mark.parametrize(
    "tamper,expected",
    [
        (lambda p: p["source"].update(pipeline="amd-ci"), "current-parity-source"),
        (lambda p: p["summary"].update(main_complete_groups=3), "current-parity-counts"),
        (lambda p: p["summary"].update(main_applicable_rate_pct=97), "current-parity-rate"),
        (lambda p: p["groups"][0].update(state="existing"), "current-parity-rows"),
        (
            lambda p: _mirror_row(p, "optional").update(required=True),
            "current-mirror-provenance",
        ),
        (
            lambda p: _mirror_row(p, "native").update(
                source_url="https://example.invalid/stale.yaml"
            ),
            "current-mirror-provenance",
        ),
        (
            lambda p: p["mirror_inventory"]["summary"]["by_kind"].update(native=0),
            "current-mirror-kinds",
        ),
        (
            lambda p: _mirror_row(p, "native").update(kind="gpu_mirror"),
            "current-mirror-kinds",
        ),
        (
            lambda p: p["mirror_inventory"]["rows"].pop(),
            "current-mirror-source",
        ),
    ],
)
def test_current_source_parity_audit_rejects_legacy_counts_and_stale_source_links(
    tmp_path, tamper, expected
):
    payload = _current_parity_fixture()
    tamper(payload)
    audit = DashboardAudit(tmp_path)
    audit.audit_current_source_parity(payload, "fixture.json")
    assert expected in {finding.code for finding in audit.report.errors}


def _columnar_latency_fixture():
    from vllm.ci.nightly_latency import JOB_COLUMNS

    latency = _current_latency_fixture()
    latency["job_columns"] = list(JOB_COLUMNS)
    for row in latency["rows"]:
        for side in ("amd",):
            for sample in row[side]["samples"]:
                sample["jobs"] = [[job[column] for column in JOB_COLUMNS] for job in sample["jobs"]]
    return latency


def test_current_latency_audit_reconstructs_lossless_columnar_job_evidence(tmp_path):
    latency = _columnar_latency_fixture()
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(latency, "fixture.json")
    assert not audit.report.errors
    assert (
        audit._normalize_current_latency_evidence(latency, "fixture.json")
        == _current_latency_fixture()
    )
    assert isinstance(latency["rows"][0]["amd"]["samples"][0]["jobs"][0], list)


@pytest.mark.parametrize(
    "tamper",
    [
        lambda p: p["job_columns"].reverse(),
        lambda p: p["job_columns"].append("unknown"),
        lambda p: p.update(job_columns=None),
        lambda p: p.pop("job_columns"),
        lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].pop(),
        lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].append("extra"),
        lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].__setitem__(0, 123),
        lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].__setitem__(3, None),
        lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].__setitem__(8, True),
        lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].__setitem__(8, "10"),
        lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].__setitem__(8, float("nan")),
        lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].__setitem__(8, -1),
        lambda p: p["rows"][0]["amd"]["samples"][0]["jobs"][0].__setitem__(8, 10**999),
        lambda p: p["rows"][0]["amd"]["samples"][0].update(jobs=None),
        lambda p: p["rows"][0]["amd"]["samples"][0].update(jobs=[{"job_id": "mixed"}]),
        lambda p: p.update(rows={}),
        lambda p: p["rows"].__setitem__(0, "malformed"),
        lambda p: p["rows"][0].update(upstream={"sample_count": 0, "samples": {}}),
        lambda p: p["rows"][0]["amd"]["samples"].__setitem__(0, "malformed"),
    ],
)
def test_current_latency_audit_rejects_malformed_columnar_job_evidence(tmp_path, tamper):
    latency = _columnar_latency_fixture()
    tamper(latency)
    audit = DashboardAudit(tmp_path)
    audit.audit_current_nightly_latency(latency, "fixture.json")
    assert "latency-job-representation" in {finding.code for finding in audit.report.errors}


def _current_main_matrix_replay_fixture(tmp_path):
    from collect_ci import _current_scope_results, _scope_nightly_build
    from vllm.ci.analyzer import compute_build_summary
    from vllm.ci.models import TestResult
    from vllm.collect_amd_test_matrix import (
        RAW_YAML_URL_TEMPLATE,
        build_matrix,
        build_buildkite_job_index,
        parse_main_ci_steps,
    )
    from vllm.main_ci_definitions import MainCISnapshot

    sha = "a" * 40
    snapshot = MainCISnapshot(
        sha,
        {
            ".buildkite/ci_config.yaml": {"job_dirs": [".buildkite/test_areas"]},
            ".buildkite/test_areas/example.yaml": {
                "group": "Example",
                "steps": [
                    {
                        "key": "cuda-shared",
                        "label": ":nvidia: (H100) Shared workload",
                        "device": "h100",
                        "commands": ["pytest tests/shared.py"],
                        "mirror": {
                            "amd": {"label": ":amd: (MI250) Shared workload", "device": "mi300_1"}
                        },
                    },
                    {
                        "key": "amd-native",
                        "label": ":amd: (MI355) Native workload",
                        "device": "mi355_dpx",
                        "commands": ["pytest tests/native.py"],
                    },
                ],
            },
        },
        "2026-10-08T20:00:00Z",
        "b" * 40,
    )
    build_url = "https://buildkite.com/vllm/ci/builds/93523"
    build = {
        "number": 93523,
        "commit": sha,
        "branch": "main",
        "state": "passed",
        "message": "Full CI run - nightly",
        "web_url": build_url,
        "created_at": "2026-10-08T06:00:00Z",
        "finished_at": "2026-10-08T08:00:00Z",
        "jobs": [
            {
                "type": "script",
                "id": "00000000-0000-4000-8000-000000000001",
                "state": "passed",
                "name": ":amd: (MI250) Shared workload",
                "agent": {"meta_data": ["queue=amd_mi300_1"]},
                "agent_query_rules": ["queue=amd_mi250_1"],
            },
            {
                "type": "script",
                "id": "00000000-0000-4000-8000-000000000002",
                "state": "passed",
                "name": "AMD: :amd: (MI355 DPX) Native workload (mi355_dpx)",
                "agent_query_rules": ["queue=amd_mi355_dpx"],
            },
        ],
    }
    steps, arches = parse_main_ci_steps(snapshot)
    matrix = build_matrix(
        steps,
        arches,
        build_buildkite_job_index(build, []),
        build,
        {},
        {},
        [],
        RAW_YAML_URL_TEMPLATE.format(commit=sha),
    )
    matrix["source"].update(
        pipeline="ci",
        definition_source="main_ci_inline_and_native_amd",
        commit_sha=sha,
        runtime_source_commit_sha=sha,
        hardware_scope="amd_mi_gpu", job_scope="amd_gpu",
    )
    output = tmp_path / "data/vllm/ci"
    output.mkdir(parents=True)
    (output / "analytics.json").write_text(json.dumps({"ci": {"builds": [build]}}))
    # Current nightly 93523 has this same stale MI250 decorator on a pinned
    # MI300 route. Only the exact observed attempt can supply physical routing;
    # requested routing and display labels cannot replace that evidence.
    results = [TestResult(
        test_id="__job_level__", name="__job_level__", classname="",
        status="passed", duration_secs=0.0, failure_message="",
        job_name=job["name"], job_id=job["id"], step_id="",
        build_number=build["number"], pipeline="ci", date="2026-10-08",
    ) for job in build["jobs"]]
    from unittest.mock import patch
    with patch("vllm.main_ci_definitions.runtime_snapshot", return_value=snapshot), patch("collect_ci._SOURCE_SCOPE_INDEXES", {}):
        scoped_build = _scope_nightly_build(json.loads(json.dumps(build)), "amd")
    routed_results = _current_scope_results(results, "amd", scoped_build)
    health = compute_build_summary(scoped_build, routed_results, "amd").to_dict()
    (output / "ci_health.json").write_text(json.dumps({"hardware_scope": "amd_mi_gpu", "job_scope": "amd_gpu", "amd": {"latest_build": health}}))
    results_dir = output / "test_results"
    results_dir.mkdir()
    (results_dir / "2026-10-08_amd.jsonl").write_text(
        "".join(json.dumps(result.to_dict()) + "\n" for result in routed_results)
    )
    return matrix, output


def test_current_matrix_audit_replays_per_file_main_sources_and_exact_ci_jobs(tmp_path):
    matrix, output = _current_main_matrix_replay_fixture(tmp_path)
    (output / "amd_test_matrix.json").write_text(json.dumps(matrix))
    audit = DashboardAudit(tmp_path)
    audit.audit_amd_matrix()
    assert not audit.report.errors
    assert matrix["summary"]["latest_matched_cells"] == 2
    health = json.loads((output / "ci_health.json").read_text())["amd"]["latest_build"]
    assert set(health["by_hardware"]) == {"mi300", "mi355"}
    assert health["by_hardware"]["mi300"]["groups"] == 1
    assert all(
        member["source_url"].endswith("/.buildkite/test_areas/example.yaml")
        for group in matrix["health_groups"]
        for member in group["members"]
    )


@pytest.mark.parametrize("tamper", ["pin", "build", "empty_job", "extra_query", "both_job_ids"])
def test_current_matrix_audit_rejects_forged_source_pins_and_job_structure(tmp_path, tamper):
    matrix, output = _current_main_matrix_replay_fixture(tmp_path)
    if tamper == "pin":
        for row in matrix["rows"]:
            for cell in row["cells"].values():
                for variant in cell.get("variants", []):
                    for entry in [variant, *variant.get("entries", [])]:
                        entry["source_url"] = entry["source_url"].replace("a" * 40, "b" * 40)
        expected = "matrix-best-hardware-member-source"
    else:
        changes = {
            "build": "https://buildkite.com/vllm/ci/builds/93524/steps/canvas?jid=job&tab=output",
            "empty_job": "https://buildkite.com/vllm/ci/builds/93523/steps/canvas?jid=&tab=output",
            "extra_query": "https://buildkite.com/vllm/ci/builds/93523/steps/canvas?jid=job&unknown=1",
            "both_job_ids": "https://buildkite.com/vllm/ci/builds/93523/steps/canvas?jid=job&sid=step",
        }
        for row in matrix["rows"]:
            for cell in row["cells"].values():
                if cell.get("exists"):
                    cell["latest_url"] = changes[tamper]
        expected = "matrix-current-build-link"
    (output / "amd_test_matrix.json").write_text(json.dumps(matrix))
    audit = DashboardAudit(tmp_path)
    audit.audit_amd_matrix()
    assert expected in {finding.code for finding in audit.report.errors}


def _current_ci_core_fixture(tmp_path):
    matrix, output = _current_main_matrix_replay_fixture(tmp_path)
    (output / "amd_test_matrix.json").write_text(json.dumps(matrix))
    (output / "test_group_parity.json").write_text(json.dumps(_current_parity_fixture()))
    (output / "analytics.json").write_text("old analytics must not be read")
    (output / "operations_v2.json").write_text("old Operations must not be read")
    return output


def test_ci_core_only_runs_existing_strict_raw_methods_without_old_analytics_or_operations(
    tmp_path, monkeypatch, capsys,
):
    output = _current_ci_core_fixture(tmp_path)
    before = {path.relative_to(tmp_path): path.read_bytes()
              for path in tmp_path.rglob("*") if path.is_file()}
    calls = []
    for name in ("audit_ci_health", "audit_amd_matrix", "audit_current_source_parity"):
        original = getattr(DashboardAudit, name)

        def record(self, *args, _original=original, _name=name, **kwargs):
            assert self.allow_publication_fallback is False
            calls.append((_name, args, kwargs))
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(DashboardAudit, name, record)
    monkeypatch.setattr(audit_module, "ROOT", tmp_path)

    assert audit_module.main(["--ci-core-only", "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] == []
    assert [call[0] for call in calls] == [
        "audit_ci_health", "audit_amd_matrix", "audit_current_source_parity",
    ]
    assert calls[1][2] == {"validate_analytics": False}
    assert calls[2][1][1] == "data/vllm/ci/test_group_parity.json"
    assert set(report["metrics"]) == {"ci_health", "amd_matrix"}
    assert {path.relative_to(tmp_path): path.read_bytes()
            for path in tmp_path.rglob("*") if path.is_file()} == before

    # The mandatory full auditor still compares the independently collected
    # analytics build; only the explicit early mode skips this dependency.
    (output / "analytics.json").write_text(json.dumps({"ci": {"builds": [{"number": 93524}]}}))
    complete = DashboardAudit(tmp_path, allow_publication_fallback=False)
    complete.audit_amd_matrix()
    assert "matrix-analytics-build" in {finding.code for finding in complete.report.errors}


@pytest.mark.parametrize("tamper,expected", [
    ("routing", "current-runtime-result-scope"),
    ("matrix_source", "matrix-current-source"),
    ("source_parity", "current-parity-source"),
    ("missing_results", "ci-core-result-missing"),
    ("empty_amd_results", "ci-core-result-evidence"),
    ("invalid_result", "ci-core-result-evidence"),
    ("runtime_commit", "ci-core-runtime-commit"),
    ("malformed_health", "ci-core-object"),
])
def test_ci_core_only_fails_fatal_raw_routing_matrix_and_current_source_errors(
    tmp_path, monkeypatch, capsys, tamper, expected,
):
    output = _current_ci_core_fixture(tmp_path)
    if tamper == "routing":
        path = output / "test_results/2026-10-08_amd.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[0]["job_name"] = ":nvidia: (H100) Shared workload"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    elif tamper == "matrix_source":
        path = output / "amd_test_matrix.json"
        payload = json.loads(path.read_text())
        payload["source"]["runtime_source_commit_sha"] = "b" * 40
        path.write_text(json.dumps(payload))
    elif tamper == "source_parity":
        path = output / "test_group_parity.json"
        payload = json.loads(path.read_text())
        payload["source"]["pipeline"] = "amd-ci"
        path.write_text(json.dumps(payload))
    elif tamper == "missing_results":
        (output / "test_results/2026-10-08_amd.jsonl").unlink()
    elif tamper.startswith("empty_"):
        suffix = "amd" if tamper == "empty_amd_results" else "upstream"
        (output / f"test_results/2026-10-08_{suffix}.jsonl").write_text("\n")
    elif tamper == "invalid_result":
        (output / "test_results/2026-10-08_amd.jsonl").write_text("{}\n")
    elif tamper == "runtime_commit":
        path = output / "ci_health.json"
        payload = json.loads(path.read_text())
        payload["amd"]["latest_build"]["commit"] = "b" * 12
        path.write_text(json.dumps(payload))
    else:
        (output / "ci_health.json").write_text("[]")
    monkeypatch.setattr(audit_module, "ROOT", tmp_path)

    assert audit_module.main(["--ci-core-only", "--format", "json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert expected in {finding["code"] for finding in report["errors"]}
    assert not report["degradations"]


def test_ci_core_only_publishes_cross_view_count_drift_as_a_degradation(
    tmp_path, monkeypatch, capsys,
):
    output = _current_ci_core_fixture(tmp_path)
    path = output / "ci_health.json"
    payload = json.loads(path.read_text())
    payload["amd"]["latest_build"]["by_hardware"]["mi300"]["groups"] = 9
    path.write_text(json.dumps(payload))
    monkeypatch.setattr(audit_module, "ROOT", tmp_path)

    assert audit_module.main(["--ci-core-only", "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["errors"] == []
    assert [row["code"] for row in report["degradations"]] == ["matrix-health-hardware-count"]


def test_ci_core_only_reports_a_crashing_check_as_a_ci_core_finding(
    tmp_path, monkeypatch, capsys,
):
    _current_ci_core_fixture(tmp_path)
    monkeypatch.setattr(audit_module, "ROOT", tmp_path)
    monkeypatch.setattr(
        DashboardAudit, "audit_ci_core", lambda self: {}["unexpected upstream shape"]
    )

    # Exit 3: the crash proves nothing about the data, so callers keep it.
    assert audit_module.main(["--ci-core-only", "--format", "json"]) == 3
    [finding] = json.loads(capsys.readouterr().out)["errors"]
    assert finding["code"] == "audit-check-crashed"
    assert finding["context"] == {"check": "audit_ci_core", "surfaces": ["ci_core"]}


def test_queue_lifecycle_only_reports_a_crashing_check_as_inconclusive(
    tmp_path, monkeypatch, capsys,
):
    """A crash in the focused lifecycle audit is not a finding about the data."""
    output = tmp_path / "queue_lifecycle.json"
    output.write_text(json.dumps(_queue_lifecycle_audit_payload()))

    def crash(self, source_path=None, *, require_current_scope=False):
        raise KeyError("unexpected upstream shape")

    monkeypatch.setattr(DashboardAudit, "audit_queue_lifecycle", crash)
    args = ["--queue-lifecycle-only", "--queue-lifecycle-path", str(output)]
    assert audit_module.main([*args, "--format", "json"]) == 3
    [finding] = json.loads(capsys.readouterr().out)["errors"]
    assert finding["code"] == "audit-check-crashed"
    assert finding["context"]["surfaces"] == ["queue_lifecycle"]


@pytest.mark.parametrize("commit", ["a" * 12, "a" * 40])
def test_ci_core_accepts_exact_full_or_public_runtime_commit(tmp_path, commit):
    output = _current_ci_core_fixture(tmp_path)
    path = output / "ci_health.json"
    health = json.loads(path.read_text())
    for side in ("amd",):
        health[side]["latest_build"]["commit"] = commit
    path.write_text(json.dumps(health))
    audit = DashboardAudit(tmp_path, allow_publication_fallback=False)
    audit.audit_ci_core()
    assert audit.report.errors == []


def test_ci_core_rejects_cuda_role_and_foreign_hardware_aggregates(tmp_path):
    output = _current_ci_core_fixture(tmp_path)
    path = output / "ci_health.json"
    original = json.loads(path.read_text())
    for hardware in ("cpu", "amd_cpu", "h200 mig 18gb", "dgx", "4xb200", "unknown"):
        health = copy.deepcopy(original)
        health["amd"]["latest_build"]["by_hardware"] = {hardware: {"groups": 1}}
        path.write_text(json.dumps(health))
        audit = DashboardAudit(tmp_path, allow_publication_fallback=False)
        audit.audit_ci_core()
        assert "current-runtime-hardware-scope" in {finding.code for finding in audit.report.errors}
    original["upstream"] = {"latest_build": original["amd"]["latest_build"]}
    path.write_text(json.dumps(original))
    audit = DashboardAudit(tmp_path, allow_publication_fallback=False)
    audit.audit_ci_core()
    assert "current-runtime-hardware-scope" in {finding.code for finding in audit.report.errors}


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("pipelines", [["ci"], ["amd-ci"], ["amd-ci", "ci"], [], None, "ci"])
def test_current_operations_agent_health_requires_ci_scope_even_for_fallback(tmp_path, fallback, pipelines):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "operations_v2.json").write_text(json.dumps({
        "schema_version": 2,
        "amd_agent_health": {"pipelines": pipelines},
    }))
    audit = DashboardAudit(tmp_path, allow_publication_fallback=fallback)
    audit.audit_operations_v2()
    codes = {finding.code for finding in audit.report.errors}
    assert ("operations-agent-health-pipeline-scope" in codes) is (pipelines != ["ci"])


def test_manual_agent_health_audit_preserves_explicit_legacy_scope_compatibility(tmp_path):
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health({"amd_agent_health": {
        "pipelines": ["amd-ci", "ci"],
        "window_options": [{"hours": 24}],
        "cofailure_window_options": [{"minutes": 10}],
        "default_cofailure_window_mins": 10,
        "node_days": [], "failing_runs": [],
    }}, "manual-agent-health.json")
    assert audit.report.errors == []


def _agent_started_coverage_fixture(days=3, dropped=0, version=1):
    end = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
    start = (end - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    health = {
        "pipelines": ["ci"], "generated_at": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "max_window_days": 60,
        # Valid older observations remain outside a short fresh proof interval.
        "node_days": [{"d": "2026-08-20", "nd": "old-observed-node", "a": [1, 0, 0, 0], "n": [0, 0, 0, 0]}],
        "retention": {
            "configured_days": 60, "original_day_count": 5, "byte_limited": dropped > 0,
            "retained_day_count": 5 - dropped, "dropped_oldest_day_count": dropped,
            "pipeline_scope": {
                "version": 1, "basis": "terminal_jobs_by_started_at",
                "requested_days": days, "collected_from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "collected_to": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "exhaustive": True, "complete_window": days == 60 and dropped == 0,
                "discovery_legs": {"created": True, "older_finished": True, "older_active": True},
                "active_build_states": ["creating", "scheduled", "running", "failing", "blocked", "canceling"],
                "attempt_policy": "every_executed_attempt",
                "terminal_time_policy": "finished_at_or_terminal_build_bound_for_canceled",
            },
        },
    }
    if version in (2, 3):
        scope = health["retention"]["pipeline_scope"]
        scope.update(
            version=version,
            basis="terminal_jobs_by_build_created_at",
            eligible_completion="current_ci_build_creation_cohort_with_provable_completion",
            day_basis="build_created_at_utc",
            discovery_legs={"created": True},
        )
        del scope["active_build_states"]
        if version == 3:
            scope["branch"] = "main"
            health.update(branches=["main"], job_scope="amd_gpu", hardware_scope="amd_mi_gpu")
    return health


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_current_agent_health_rejects_all_branch_proof_as_main_even_for_fallback(tmp_path, fallback, version):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    health = _agent_started_coverage_fixture(version=version)
    (ci / "operations_v2.json").write_text(json.dumps({"schema_version": 2, "amd_agent_health": health}))
    audit = DashboardAudit(tmp_path, allow_publication_fallback=fallback)
    audit.audit_operations_v2()
    codes = {finding.code for finding in audit.report.errors}
    assert ("operations-agent-health-main-scope" in codes) is (version != 3)


@pytest.mark.parametrize("location,field,value", [
    ("proof", "branch", None), ("proof", "branch", "feature"),
    ("proof", "branch", ["main"]), ("proof", "branch", True),
    ("payload", "branches", None), ("payload", "branches", "main"),
    ("payload", "branches", ["main", "feature"]), ("payload", "branches", ["main", "main"]),
    ("payload", "branches", []), ("payload", "hardware_scope", "amd_gpu"),
    ("payload", "job_scope", "all_jobs"),
])
def test_agent_main_proof_requires_consistent_exact_branch_and_mi_scope(tmp_path, location, field, value):
    health = _agent_started_coverage_fixture(version=3)
    target = health["retention"]["pipeline_scope"] if location == "proof" else health
    target[field] = value
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert {finding.code for finding in audit.report.errors} == {"operations-agent-health-started-coverage"}


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("location", ["proof", "payload"])
def test_legacy_agent_proof_cannot_be_promoted_with_only_a_main_label(tmp_path, version, location):
    health = _agent_started_coverage_fixture(version=version)
    if location == "proof":
        health["retention"]["pipeline_scope"]["branch"] = "main"
    else:
        health["branches"] = ["main"]
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "manual-agent-health.json")
    assert {finding.code for finding in audit.report.errors} == {"operations-agent-health-started-coverage"}


@pytest.mark.parametrize("days,dropped", [(3, 0), (60, 0), (60, 1)])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_agent_started_job_proof_validates_only_fresh_interval_and_retention(tmp_path, days, dropped, version):
    health = _agent_started_coverage_fixture(days, dropped, version)
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert audit.report.errors == []


@pytest.mark.parametrize("field,value", [
    ("version", True), ("basis", "builds_by_created_at"), ("requested_days", True),
    ("requested_days", 0), ("requested_days", 61),
    ("collected_from", "2026-08-01T00:00:00Z"),
    ("collected_from", "2026-10-06T12:00:00Z"),
    ("collected_from", "2026-10-06T00:00:00"),
    ("collected_from", "2026-10-06T00:00:00+03:00"),
    ("collected_to", "2026-10-09T13:00:00Z"),
    ("collected_to", "2026-10-09T12:00:00.123Z"),
    ("exhaustive", 1), ("exhaustive", False),
    ("discovery_legs", {"created": True, "older_finished": True}),
    ("discovery_legs", {"created": 1, "older_finished": True, "older_active": True}),
    ("discovery_legs", {"created": True, "older_finished": True, "older_active": True, "other": True}),
    ("active_build_states", ["running"]), ("active_build_states", [{}]),
    ("attempt_policy", "all_attempts"), ("terminal_time_policy", "state_only"),
    ("complete_window", 1), ("complete_window", True),
])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_agent_started_job_proof_rejects_false_or_malformed_authority(tmp_path, field, value, version):
    health = _agent_started_coverage_fixture(version=version)
    health["retention"]["pipeline_scope"][field] = value
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert {finding.code for finding in audit.report.errors} == {"operations-agent-health-started-coverage"}


@pytest.mark.parametrize("tamper", ["clock", "configured", "pruned", "accounting", "scope_type", "missing_byte_limit", "byte_limit_type"])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_agent_started_job_proof_rejects_clock_and_pruned_complete_window(tmp_path, tamper, version):
    health = _agent_started_coverage_fixture(60, version=version)
    if tamper == "clock":
        health["generated_at"] = "2026-10-09T11:00:00Z"
    elif tamper == "configured":
        health["retention"]["configured_days"] = 3
    elif tamper == "pruned":
        health["retention"]["dropped_oldest_day_count"] = 1
        health["retention"]["retained_day_count"] = 4
    elif tamper == "accounting":
        health["retention"]["retained_day_count"] = 4
    elif tamper == "missing_byte_limit":
        del health["retention"]["byte_limited"]
    elif tamper == "byte_limit_type":
        health["retention"]["byte_limited"] = "false"
    else:
        health["retention"]["pipeline_scope"] = []
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert {finding.code for finding in audit.report.errors} == {"operations-agent-health-started-coverage"}


@pytest.mark.parametrize("field,value", [
    ("version", 1), ("version", 3), ("basis", "terminal_jobs_by_started_at"),
    ("eligible_completion", None), ("eligible_completion", "terminal_state_only"),
    ("day_basis", None), ("day_basis", "job_started_at_utc"),
    ("finished_job_source", "buildkite_rest_parent_finished_at"),
    ("finished_job_source", "buildkite_graphql_organization_jobs_finished_at_utc"),
    ("discovery_legs", {"created": False}),
    ("discovery_legs", {"created": 1}),
    ("discovery_legs", {"created": True, "older_finished": True, "recent_finished_jobs": False}),
    ("discovery_legs", {"created": True, "older_finished": True, "older_active": True}),
    ("active_build_states", None),
    ("active_build_states", ["creating", "scheduled", "running", "failing", "blocked", "canceling"]),
])
def test_agent_created_cohort_proof_rejects_mixed_or_unproven_completion_scope(tmp_path, field, value):
    health = _agent_started_coverage_fixture(version=2)
    health["retention"]["pipeline_scope"][field] = value
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert {finding.code for finding in audit.report.errors} == {"operations-agent-health-started-coverage"}


@pytest.mark.parametrize("field", [
    "version", "basis", "requested_days", "collected_from", "collected_to", "exhaustive",
    "complete_window", "discovery_legs", "attempt_policy", "terminal_time_policy",
    "eligible_completion", "day_basis",
])
def test_agent_created_cohort_proof_requires_every_completion_authority_field(tmp_path, field):
    health = _agent_started_coverage_fixture(version=2)
    del health["retention"]["pipeline_scope"][field]
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert {finding.code for finding in audit.report.errors} == {"operations-agent-health-started-coverage"}


@pytest.mark.parametrize("pipelines", [None, [], ["amd-ci"], ["amd-ci", "ci"], ["ci", "ci"]])
def test_agent_created_cohort_proof_requires_exact_current_ci_pipeline_scope(tmp_path, pipelines):
    health = _agent_started_coverage_fixture(version=2)
    health["pipelines"] = pipelines
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert {finding.code for finding in audit.report.errors} == {"operations-agent-health-started-coverage"}


@pytest.mark.parametrize("field", ["eligible_completion", "day_basis"])
def test_agent_legacy_started_job_proof_rejects_mixed_finished_job_authority(tmp_path, field):
    health = _agent_started_coverage_fixture()
    health["retention"]["pipeline_scope"][field] = _agent_started_coverage_fixture(version=2)["retention"]["pipeline_scope"][field]
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert {finding.code for finding in audit.report.errors} == {"operations-agent-health-started-coverage"}


@pytest.mark.parametrize("scope", [None, {}, {"collected_from": "2026-08-01T00:00:00Z", "complete_window": True}])
def test_legacy_ci_history_remains_observed_without_started_job_authority(tmp_path, scope):
    health = _agent_started_coverage_fixture()
    health["retention"]["pipeline_scope"] = scope
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert audit.report.errors == []


def test_operations_entrypoint_validates_explicit_started_job_proof(tmp_path):
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    health = _agent_started_coverage_fixture()
    health["retention"]["pipeline_scope"]["complete_window"] = True
    (ci / "operations_v2.json").write_text(json.dumps({"schema_version": 2, "amd_agent_health": health}))
    audit = DashboardAudit(tmp_path, allow_publication_fallback=True)
    audit.audit_operations_v2()
    assert "operations-agent-health-started-coverage" in {finding.code for finding in audit.report.errors}


@pytest.mark.parametrize("days", [3, 60])
@pytest.mark.parametrize("version", [1, 2])
def test_started_job_proof_matches_real_generation_retention_contract(tmp_path, days, version):
    from vllm.collect_agent_health import _prepare_generation

    health = _agent_started_coverage_fixture(days, version=version)
    now = datetime.fromisoformat(health["generated_at"].replace("Z", "+00:00"))
    generation = _prepare_generation(
        health["node_days"], [], now, pipelines=("ci",),
        pipeline_scope=health["retention"]["pipeline_scope"],
    )
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(generation["payload"], "data/vllm/ci/operations_v2.json")
    assert audit.report.errors == []


def test_started_job_source_coverage_can_be_complete_with_bounded_failure_links(tmp_path):
    health = _agent_started_coverage_fixture(60)
    health["retention"]["byte_limited"] = True
    audit = DashboardAudit(tmp_path)
    audit.audit_agent_health_started_coverage(health, "data/vllm/ci/operations_v2.json")
    assert audit.report.errors == []


def _large_current_latency_bundle(tmp_path):
    latency = _current_latency_fixture()
    template = latency["rows"][0]
    latency["rows"] = []
    for group_index in range(225):
        row = copy.deepcopy(template)
        row["label"] = f"Shared workload {group_index}"
        row["id"] = row["label"].lower()
        for side in ("amd",):
            for sample in row[side]["samples"]:
                original = sample["jobs"][0]
                sample["jobs"] = []
                for shard in range(8):
                    job = copy.deepcopy(original)
                    job["job_id"] = f"00000000-0000-4000-8000-{1 if side == 'amd' else 2}{sample['build_number']:05d}{group_index:03d}{shard:03d}"
                    job["url"] = sample["build_url"] + "#" + job["job_id"]
                    job["raw_name"] = f"{original['raw_name']} {group_index}"
                    sample["jobs"].append(job)
        latency["rows"].append(row)
    output = tmp_path / "data/vllm/ci/operations_v2.json"
    output.parent.mkdir(parents=True)
    (output.parent / "queue_lifecycle.json").write_text("{}\n")
    manifest = operations_module.write_snapshot_bundle(output, {
        "schema_version": 2, "hardware_scope": "amd_mi_gpu",
        "generated_at": latency["generated_at"], "latency": latency,
    }, log=False)
    return output.parent, manifest


def test_operations_bundle_accepts_current_latency_above_retired_comparison_limit(tmp_path):
    from vllm.operations_bundle_contract import (
        OPERATIONS_CANARY_BUNDLE_MAX_BYTES, OPERATIONS_CANARY_SECTION_MAX_BYTES,
    )

    _output, manifest = _large_current_latency_bundle(tmp_path)
    assert manifest["bundle_version"] == 5
    assert 1_500_000 < manifest["sections"]["comparison"]["bytes"] <= OPERATIONS_CANARY_SECTION_MAX_BYTES["comparison"]
    assert OPERATIONS_CANARY_SECTION_MAX_BYTES["comparison"] == 6 * 1024 * 1024
    assert OPERATIONS_CANARY_BUNDLE_MAX_BYTES == 32 * 1024 * 1024
    audit = DashboardAudit(tmp_path)
    audit.audit_operations_bundle()
    assert audit.report.errors == []
    assert audit.report.metrics["operations_bundle"]["canary_bundle_bytes"] <= OPERATIONS_CANARY_BUNDLE_MAX_BYTES


def test_operations_bundle_rejects_latency_one_byte_above_shared_allocation(tmp_path):
    from vllm.operations_bundle_contract import OPERATIONS_CANARY_SECTION_MAX_BYTES
    from vllm.publication_surfaces import finding_surfaces

    output, manifest = _large_current_latency_bundle(tmp_path)
    descriptor = manifest["sections"]["comparison"]
    path = output / descriptor["path"]
    limit = OPERATIONS_CANARY_SECTION_MAX_BYTES["comparison"]
    raw = path.read_bytes()
    path.write_bytes(raw + b" " * (limit + 1 - len(raw)))
    descriptor["bytes"] = path.stat().st_size
    (output / "operations_v2_manifest.json").write_text(json.dumps(manifest))
    audit = DashboardAudit(tmp_path)
    audit.audit_operations_bundle()
    errors = {finding.code: finding for finding in audit.report.errors}
    assert {"operations-comparison-payload-budget", "operations-health-payload-budget"} == set(errors)
    assert str(limit) in errors["operations-comparison-payload-budget"].message
    assert finding_surfaces(errors["operations-comparison-payload-budget"]) == frozenset({"ci_analytics"})


def test_operations_bundle_still_enforces_shared_32_mib_aggregate_cap(tmp_path, monkeypatch):
    from vllm import operations_bundle_contract as contract

    output, manifest = _large_current_latency_bundle(tmp_path)
    assert contract.OPERATIONS_CANARY_BUNDLE_MAX_BYTES == 32 * 1024 * 1024
    # The real additive allocations fit below32MiB. Allow a larger fixture
    # nightly solely to exercise the independent aggregate guard after every
    # individual section has passed its own declared test allowance.
    monkeypatch.setitem(contract.OPERATIONS_CANARY_SECTION_MAX_BYTES, "nightly", 12 * 1024 * 1024)
    for name in ("nightly", "amd_test_health", "amd_agent_health", "comparison"):
        descriptor = manifest["sections"][name]
        path = output / descriptor["path"]
        raw = path.read_bytes()
        path.write_bytes(raw + b" " * (contract.OPERATIONS_CANARY_SECTION_MAX_BYTES[name] - len(raw)))
        descriptor["bytes"] = path.stat().st_size
    (output / "operations_v2_manifest.json").write_text(json.dumps(manifest))
    audit = DashboardAudit(tmp_path)
    audit.audit_operations_bundle()
    assert [finding.code for finding in audit.report.errors] == ["operations-health-payload-budget"]
    assert f"limit is {32 * 1024 * 1024} bytes" in audit.report.errors[0].message


def _completed_current_retry_fixture(tmp_path):
    from vllm.ci.nightly_latency import build_current_nightly_latency

    output = _current_ci_core_fixture(tmp_path)
    for path in output.rglob("*"):
        if path.is_file() and path.suffix in {".json", ".jsonl"} and path.name not in {"analytics.json", "operations_v2.json"}:
            path.write_text(path.read_text().replace("93523", "93244").replace("2026-10-08", "2026-10-07"))
    for side in ("amd",):
        old = output / f"test_results/2026-10-08_{side}.jsonl"
        old.rename(output / f"test_results/2026-10-07_{side}.jsonl")
        # A retained newer legacy shard must never displace the exact current
        # completed signal or contribute a job to this transaction.
        old.write_text(json.dumps({"pipeline": "amd-ci", "build_number": 14276,
            "job_id": "legacy-job", "job_name": "mi250_1: Legacy test"}) + "\n")
    health = json.loads((output / "ci_health.json").read_text())
    health["generated_at"] = "2026-10-09T01:00:00Z"
    for side in ("amd",):
        signal = health[side]["latest_build"]
        health[side]["latest_test_signal_build"] = signal
        health[side]["latest_pipeline_build"] = {**signal,
            "build_number": 93523, "build_url": "https://buildkite.com/vllm/ci/builds/93523",
            "created_at": "2026-10-08T06:00:00Z", "date": "2026-10-08",
            "state": "running", "active_retry": True, "has_test_results": False}
    (output / "ci_health.json").write_text(json.dumps(health))
    jobs = []
    for side in ("amd",):
        for raw in (output / f"test_results/2026-10-07_{side}.jsonl").read_text().splitlines():
            row = json.loads(raw)
            jobs.append({"job_id": row["job_id"], "raw_name": row["job_name"], "name": row["job_name"],
                "q": "gpu_1" if side == "upstream" else "amd_mi355_dpx" if "Native" in row["job_name"] else "amd_mi300_1",
                "state": "passed", "url": f"https://buildkite.com/vllm/ci/builds/93244#{row['job_id']}",
                "started_at": "2026-10-07T06:00:00Z", "finished_at": "2026-10-07T08:00:00Z"})
    completed = {"number": 93244, "commit": "a" * 40, "branch": "main", "state": "passed",
        "message": "Full CI run - nightly", "web_url": "https://buildkite.com/vllm/ci/builds/93244",
        "created_at": "2026-10-07T06:00:00Z", "finished_at": "2026-10-07T08:00:00Z", "jobs": jobs}
    builds = [{**completed, "number": 93523, "state": "running", "finished_at": None,
        "created_at": "2026-10-08T06:00:00Z", "web_url": "https://buildkite.com/vllm/ci/builds/93523"}, completed]
    for index, number in enumerate((93039, 92838, 92785, 92635)):
        date = f"2026-10-0{6-index}"
        builds.append({**completed, "number": number, "web_url": f"https://buildkite.com/vllm/ci/builds/{number}",
            "created_at": date + "T06:00:00Z", "finished_at": date + "T08:00:00Z",
            "jobs": [{**job, "url": job["url"].replace("93244", str(number)),
                "started_at": date + "T06:00:00Z", "finished_at": date + "T08:00:00Z"} for job in jobs]})
    latency = build_current_nightly_latency(builds, generated_at=health["generated_at"], source_available=True)
    analytics = {"ci": {"builds": builds, "current_nightly_latency": latency}}
    (output / "analytics.json").write_text(json.dumps(analytics))
    return output, health, analytics


def test_current_retry_transaction_uses_completed_ci_and_ignores_newer_legacy_shard(tmp_path):
    output, health, analytics = _completed_current_retry_fixture(tmp_path)
    audit = DashboardAudit(tmp_path, allow_publication_fallback=False)
    assert audit.audit_current_completed_ci_transaction() is True
    audit.audit_ci_health()
    audit.audit_amd_matrix()
    audit.audit_current_nightly_latency(analytics["ci"]["current_nightly_latency"], "fixture.json", source_builds=analytics["ci"]["builds"])
    assert audit.report.errors == []
    for side in ("amd",):
        assert audit.latest_result_file(side) == output / f"test_results/2026-10-07_{side}.jsonl"
    assert [row["number"] for row in analytics["ci"]["current_nightly_latency"]["cohort"]["nightlies"]] == [93244, 93039, 92838, 92785, 92635]
    assert health["amd"]["latest_pipeline_build"]["active_retry"] is True


def test_current_mi_audits_reject_a_cpu_definition_despite_its_observed_mi_queue(tmp_path):
    output, _, analytics = _completed_current_retry_fixture(tmp_path)
    completed = analytics["ci"]["builds"][1]
    job = completed["jobs"][0]
    # The physical MI route and old MI decorator do not override the exact
    # immutable definition's CPU-only execution semantics.
    assert job["q"] == "amd_mi300_1"
    job.update(source_no_gpu=True, source_scope_commit=completed["commit"])
    (output / "analytics.json").write_text(json.dumps(analytics))
    transaction = DashboardAudit(tmp_path, allow_publication_fallback=False)
    assert transaction.audit_current_completed_ci_transaction() is False
    assert "current-runtime-completed-results" in {finding.code for finding in transaction.report.errors}
    latency = DashboardAudit(tmp_path)
    latency.audit_current_nightly_latency(
        analytics["ci"]["current_nightly_latency"], "fixture.json",
        source_builds=analytics["ci"]["builds"],
    )
    assert "latency-hardware-scope" in {finding.code for finding in latency.report.errors}


@pytest.mark.parametrize("tamper,expected", [
    ("health_commit", "current-runtime-completed-signal"),
    ("matrix_commit", "current-runtime-completed-commit"),
    ("result_job", "current-runtime-completed-results"),
    ("result_build", "current-runtime-completed-results"),
    ("missing_result", "current-runtime-completed-results"),
    ("missing_terminal", "analytics-completed-cohort"),
    ("matching_terminal_running", "analytics-completed-cohort"),
    ("running_job", "analytics-completed-job-roster"),
    ("wrong_job_url", "analytics-completed-job-roster"),
])
def test_current_retry_transaction_rejects_unproven_completed_evidence(tmp_path, tamper, expected):
    output, health, analytics = _completed_current_retry_fixture(tmp_path)
    if tamper == "health_commit":
        health["amd"]["latest_test_signal_build"]["commit"] = "b" * 12
        (output / "ci_health.json").write_text(json.dumps(health))
    elif tamper == "matrix_commit":
        path = output / "amd_test_matrix.json"
        matrix = json.loads(path.read_text())
        matrix["source"]["runtime_source_commit_sha"] = "b" * 40
        path.write_text(json.dumps(matrix))
    elif tamper in {"result_job", "result_build", "missing_result"}:
        path = output / "test_results/2026-10-07_amd.jsonl"
        if tamper == "missing_result":
            path.unlink()
        else:
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            rows[0]["job_id" if tamper == "result_job" else "build_number"] = "foreign-job" if tamper == "result_job" else 93523
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    else:
        if tamper == "missing_terminal":
            analytics["ci"]["builds"] = [analytics["ci"]["builds"][0]]
        elif tamper == "matching_terminal_running":
            analytics["ci"]["builds"][1]["state"] = "running"
        elif tamper == "running_job":
            analytics["ci"]["builds"][1]["jobs"][0]["state"] = "running"
        else:
            analytics["ci"]["builds"][1]["jobs"][0]["url"] = "https://buildkite.com/vllm/ci/builds/93523#foreign"
        (output / "analytics.json").write_text(json.dumps(analytics))
    audit = DashboardAudit(tmp_path, allow_publication_fallback=False)
    assert audit.audit_current_completed_ci_transaction() is False
    assert expected in {finding.code for finding in audit.report.errors}


def test_retry_transaction_accepts_an_amd_complete_signal_from_a_running_build(tmp_path):
    output, health, analytics = _completed_current_retry_fixture(tmp_path)
    analytics["ci"]["builds"][1].update(state="failing", source_state="failing", finished_at=None)
    (output / "analytics.json").write_text(json.dumps(analytics))
    assert DashboardAudit(tmp_path, allow_publication_fallback=False).audit_current_completed_ci_transaction() is False

    health["amd"]["latest_test_signal_build"]["amd_complete"] = True
    (output / "ci_health.json").write_text(json.dumps(health))
    audit = DashboardAudit(tmp_path, allow_publication_fallback=False)
    assert audit.audit_current_completed_ci_transaction() is True
    assert audit.report.errors == []

    analytics["ci"]["builds"][1].update(state="canceled", source_state="canceled", finished_at="2026-10-07T08:00:00Z")
    (output / "analytics.json").write_text(json.dumps(analytics))
    assert DashboardAudit(tmp_path, allow_publication_fallback=False).audit_current_completed_ci_transaction() is False


def test_completed_retry_preserves_exact_amd_signal_before_newer_no_result_nightly(tmp_path):
    output, health, analytics = _completed_current_retry_fixture(tmp_path)
    analytics["ci"]["builds"][0].update(state="passed", finished_at="2026-10-08T08:00:00Z")
    (output / "analytics.json").write_text(json.dumps(analytics))
    audit = DashboardAudit(tmp_path, allow_publication_fallback=False)
    assert audit.audit_current_completed_ci_transaction() is True
    audit.audit_ci_health()
    audit.audit_amd_matrix()
    audit.audit_ci_core()
    assert audit.report.errors == []
    assert audit.latest_result_file("amd").name == "2026-10-07_amd.jsonl"
    assert audit_module._ci_analytics_test_signal_build(analytics, health, "amd")["number"] == 93244


def test_current_queue_audit_requires_source_proof_on_every_ci_row_and_routes_only_queue(tmp_path):
    from vllm.publication_surfaces import finding_surfaces

    queue_dir = tmp_path / "data/vllm/ci"
    queue_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    snapshot = {"ts": now, "queues": {"amd_mi300_1": {"waiting": 102, "running": 0}},
                "total_waiting": 102, "total_running": 0, "sources": {"counts": "cluster_metrics"}}
    (queue_dir / "queue_timeseries.jsonl").write_text(json.dumps(snapshot) + "\n")
    proof = {"version": 1, "source_commit": "9" * 40, "definition_tree": "a" * 40,
             "classification": "amd_mi_gpu"}
    gpu = {"pipeline": "ci", "queue": "amd_mi300_1", "commit": "9" * 12,
           "name": "CPU Offload", "url": "https://buildkite.com/vllm/ci/builds/1#job",
           "wait_min": 1, "execution_proof": proof}
    omni = {**gpu, "pipeline": "vllm-omni-amd-ci"}
    omni.pop("execution_proof")
    jobs = {"hardware_scope": "amd_mi_gpu", "execution_scope_contract": operations_module.EXECUTION_SCOPE_CONTRACT,
            "ts": now, "pending": [*[gpu.copy() for _ in range(101)], omni], "running": []}

    def check(payload):
        (queue_dir / "queue_jobs.json").write_text(json.dumps(payload))
        audit = DashboardAudit(tmp_path)
        audit.audit_queue_data(require_current_scope=True)
        return audit.report.errors

    assert check(jobs) == []
    legacy = {**jobs}
    legacy.pop("execution_scope_contract")
    assert {finding.code for finding in check(legacy)} == {"queue-runtime-execution-scope"}
    # Scope validation must cover rows beyond the first 100 display-shape checks.
    jobs["pending"][100].pop("execution_proof")
    errors = check(jobs)
    assert {finding.code for finding in errors} == {"queue-job-execution-scope"}
    assert all(finding_surfaces(finding) == frozenset({"queue"}) for finding in errors)
    historical = DashboardAudit(tmp_path)
    historical.audit_queue_data()
    assert historical.report.errors == []


@pytest.mark.parametrize("invalid", [
    {"version": True}, {"source_commit": "b" * 40}, {"definition_tree": "bad"},
    {"classification": "excluded_cpu"}, {"extra": True},
])
def test_current_queue_audit_rejects_invalid_execution_proof(tmp_path, invalid):
    queue_dir = tmp_path / "data/vllm/ci"
    queue_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    snapshot = {"ts": now, "queues": {"amd_mi300_1": {"waiting": 1, "running": 0}},
                "total_waiting": 1, "total_running": 0, "sources": {"counts": "cluster_metrics"}}
    (queue_dir / "queue_timeseries.jsonl").write_text(json.dumps(snapshot) + "\n")
    proof = {"version": 1, "source_commit": "9" * 40, "definition_tree": "a" * 40,
             "classification": "amd_mi_gpu", **invalid}
    jobs = {"hardware_scope": "amd_mi_gpu", "execution_scope_contract": operations_module.EXECUTION_SCOPE_CONTRACT,
            "ts": now, "pending": [{"pipeline": "ci", "queue": "amd_mi300_1", "commit": "9" * 12,
                "name": "GPU test", "url": "https://buildkite.com/vllm/ci/builds/1#job", "wait_min": 1,
                "execution_proof": proof}], "running": []}
    (queue_dir / "queue_jobs.json").write_text(json.dumps(jobs))
    audit = DashboardAudit(tmp_path)
    audit.audit_queue_data(require_current_scope=True)
    assert {finding.code for finding in audit.report.errors} == {"queue-job-execution-scope"}


@pytest.mark.parametrize("pipeline,workload", [
    ("amd-ci", "vllm"), ("foreign", "vllm"), (None, "vllm"), ("", "vllm"),
    (["ci"], "vllm"), ({"slug": "ci"}, "vllm"), ("ci", "omni"), ("vllm-omni-amd-ci", "vllm"),
])
def test_current_queue_audit_rejects_legacy_pipeline_or_contradictory_workload(tmp_path, pipeline, workload):
    from vllm.publication_surfaces import finding_surfaces

    queue_dir = tmp_path / "data/vllm/ci"
    queue_dir.mkdir(parents=True)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    snapshot = {"ts": now, "queues": {"amd_mi300_1": {"waiting": 1, "running": 0}},
                "total_waiting": 1, "total_running": 0, "sources": {"counts": "cluster_metrics"}}
    (queue_dir / "queue_timeseries.jsonl").write_text(json.dumps(snapshot) + "\n")
    row = {"pipeline": pipeline, "workload": workload, "queue": "amd_mi300_1", "commit": "9" * 12,
           "name": "GPU test", "url": "https://buildkite.com/vllm/ci/builds/1#job", "wait_min": 1,
           "execution_proof": {"version": 1, "source_commit": "9" * 40, "definition_tree": "a" * 40,
                               "classification": "amd_mi_gpu"}}
    jobs = {"hardware_scope": "amd_mi_gpu", "execution_scope_contract": operations_module.EXECUTION_SCOPE_CONTRACT,
            "ts": now, "pending": [row], "running": []}
    (queue_dir / "queue_jobs.json").write_text(json.dumps(jobs))
    current = DashboardAudit(tmp_path)
    current.audit_queue_data(require_current_scope=True)
    assert {finding.code for finding in current.report.errors} == {"queue-job-execution-scope"}
    assert all(finding_surfaces(finding) == frozenset({"queue"}) for finding in current.report.errors)
    historical = DashboardAudit(tmp_path)
    historical.audit_queue_data()
    assert historical.report.errors == []
