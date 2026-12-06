"""Regression tests for atomic dashboard publication-surface fallback."""

# cspell:ignore kwonlyargs nodeid

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Collection, Sequence

import pytest

from vllm import audit_dashboard_data as audit_module
from vllm import publication_surfaces as surfaces_module
from vllm import select_publication_surfaces as selector_module
from vllm.audit_dashboard_data import DashboardAudit, Finding
from vllm.publication_surfaces import (
    AGENT_HEALTH_WATCHER_STATE_PATHS,
    CI_CORE_WATCHER_STATE_PATHS,
    GLOBAL_DATA_PATHS,
    LEGACY_CI_SURFACE_SPEC,
    PRE_ANALYTICS_CI_CORE_SURFACE_SPEC,
    PRE_ANALYTICS_CI_GATING_SURFACE_SPEC,
    PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION,
    PRE_QUEUE_SPLIT_SURFACE_SPEC,
    SOURCE_SURFACES,
    SURFACE_SPECS,
    SurfaceSpec,
    finding_owners,
    finding_surfaces,
    public_manifest_ownership_path,
    surface_for_path,
)
from vllm.select_publication_surfaces import load_collector_failures, restore_surface


ROOT = Path(__file__).resolve().parents[2]


def test_surface_contract_version_has_one_owner() -> None:
    assert surfaces_module.SURFACE_CONTRACT_VERSION == 9
    assert (
        selector_module.SURFACE_CONTRACT_VERSION
        == surfaces_module.SURFACE_CONTRACT_VERSION
    )
    assert (
        audit_module.SURFACE_CONTRACT_VERSION
        == surfaces_module.SURFACE_CONTRACT_VERSION
    )


@pytest.mark.parametrize("code", ["operations-agent-health-pipeline-scope", "operations-agent-health-started-coverage"])
def test_current_agent_health_scope_finding_routes_only_to_agent_health(code) -> None:
    finding = Finding(
        "error", code,
        "Current agent health contains a legacy pipeline",
        "data/vllm/ci/operations_v2.json",
    )
    assert finding_surfaces(finding) == frozenset({"agent_health"})


def test_failed_selector_retains_pre_fallback_ci_evidence_and_both_finding_lanes(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    source = repo / selector_module.CI_HEALTH_PATH
    source.parent.mkdir(parents=True)
    def health(number):
        return {"amd": {"latest_test_signal_build": {
            "build_number": number, "branch": "main", "state": "failed",
            "commit": "a" * 40,
            "build_url": f"https://buildkite.com/vllm/ci/builds/{number}",
            "unique_test_groups": 225, "agent_id": "private-agent-identity",
            "raw_log": "private-raw-log", "token": "private-secret",
        }}}
    source.write_text(json.dumps(health(100)))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated historical health")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text(json.dumps(health(200)))
    specs = {"ci_core": SurfaceSpec(required_paths=(selector_module.CI_HEALTH_PATH,))}
    class RejectBothAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])
        def audit_publication_surface_files(self):
            return None
        def run(self):
            current = json.loads(source.read_text())["amd"]["latest_test_signal_build"]["build_number"]
            return SimpleNamespace(errors=[Finding(
                "error", "ci-health-candidate-count-mismatch" if current == 200 else "ci-health-baseline-scope-mismatch",
                "Current CI route count is inconsistent", selector_module.CI_HEALTH_PATH,
                {"build_number": current, "expected": 225, "actual": 215,
                 "agent_id": "private-agent-identity", "raw_log": "private-raw-log"},
            )], degradations=[Finding(
                "degradation", "ci-health-candidate-degraded" if current == 200 else "ci-health-baseline-degraded",
                "Current signal has incomplete coverage", selector_module.CI_HEALTH_PATH,
            )])
    monkeypatch.setattr(selector_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", RejectBothAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    outputs = tmp_path / "outputs.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))
    artifact_path = tmp_path / "selection-diagnostics.json"
    assert selector_module.main([
        "--root", str(repo), "--baseline-ref", baseline,
        "--diagnostics-output", str(artifact_path),
    ]) == 1
    artifact = json.loads(artifact_path.read_text())
    assert artifact["mode"] == "blocked"
    assert artifact["candidate_errors"][0]["code"] == "ci-health-candidate-count-mismatch"
    assert artifact["candidate_degradations"][0]["code"] == "ci-health-candidate-degraded"
    assert artifact["final_errors"][0]["code"] == "ci-health-baseline-scope-mismatch"
    assert artifact["final_degradations"][0]["code"] == "ci-health-baseline-degraded"
    captured = artifact["candidate_evidence"]["ci_health.json"]["cohorts"]["amd"]["latest_test_signal_build"]
    assert captured["build_number"] == 200
    assert captured["unique_test_groups"] == 225
    assert captured["state"] == "failed"
    assert captured["commit"] == "a" * 40
    assert captured["pipeline_from_build_url"] == "ci"
    assert captured["number_from_build_url"] == 200
    assert json.loads(source.read_text())["amd"]["latest_test_signal_build"]["build_number"] == 100
    encoded = next(line.split("=", 1)[1] for line in outputs.read_text().splitlines()
                   if line.startswith("diagnostic_findings_b64="))
    workflow = json.loads(base64.b64decode(encoded))
    assert workflow["candidate_errors"][0]["context"]["build_number"] == 200
    assert workflow["final_errors"][0]["context"]["build_number"] == 100
    for private in ("private-agent-identity", "private-raw-log", "private-secret"):
        assert private not in artifact_path.read_text()
        assert private not in json.dumps(workflow)


def test_selector_diagnostics_survive_failure_before_state_initialization(tmp_path, monkeypatch):
    output = tmp_path / "early.json"
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    assert selector_module.main([
        "--root", str(tmp_path), "--baseline-ref", "invalid",
        "--diagnostics-output", str(output),
    ]) == 1
    diagnostics = json.loads(output.read_text())
    assert diagnostics["exception_type"] == "ValueError"
    assert diagnostics["candidate_errors"] == []
    assert diagnostics["final_errors"][0]["code"] == "publication-selection-failed-before-audit"


def test_selector_diagnostics_bound_all_lanes_without_losing_initial_findings():
    finding = {"severity": "error", "code": "route-count-mismatch",
               "message": "token=private-value agent_id=private-machine 10.1.2.3 " + "x" * 2000,
               "context": {"expected": 225, "observed": 215, "agent_id": "private-machine",
                           "raw_log": "private-value", "cache": ".cache/private"},
               "surfaces": ["ci_core"]}
    state = {"mode": "blocked", **{field: [finding] * 2000 for field in selector_module.DIAGNOSTIC_FINDING_FIELDS}}
    diagnostics = {"generated_at": "2026-10-08T20:00:00Z", "_selection_state": state,
                   "candidate_evidence": {"ci_health.json": {"latest_build_number": 93523}}}
    for limit in (selector_module.SELECTION_DIAGNOSTICS_MAX_BYTES, selector_module.SELECTION_FINDINGS_OUTPUT_MAX_BYTES):
        result = selector_module._bounded_selection_diagnostics(diagnostics, max_bytes=limit)
        assert len(selector_module.pretty_json_bytes(result)) <= limit
        for field in selector_module.DIAGNOSTIC_FINDING_FIELDS:
            assert result[field][0]["code"] == "route-count-mismatch"
            counts = result["retention"][field]
            assert counts["source"] == 2000
            assert counts["published"] > 0
            assert counts["source"] == counts["published"] + counts["omitted"]
        serialized = json.dumps(result)
        for private in ("private-value", "private-machine", "10.1.2.3", ".cache/private"):
            assert private not in serialized


def test_candidate_ci_diagnostics_allow_source_routes_but_never_agent_or_log_fields(tmp_path):
    data = tmp_path / "data/vllm/ci"
    data.mkdir(parents=True)
    matrix = {"source": {"pipeline": "ci", "commit_sha": "a" * 40,
                         "latest_build_number": 93523, "token": "secret-source"},
              "summary": {"configured_definition_cases": 225},
              "rows": [{"cells": {"mi300": {"variants": [{
                  "definition_id": ".buildkite/test_areas/core.yaml#current-main",
                  "optional": True, "latest_matched": True,
                  "agent_pool": "private-agent", "latest_node": "private-node",
                  "commands": ["private-command"], "raw_log": "private-raw-log",
              }]}}}]}
    (data / "amd_test_matrix.json").write_text(json.dumps(matrix))
    cache = data / ".cache"
    cache.mkdir()
    (cache / "private-cache").write_text("private-cache-content")
    (data / "analytics.json").symlink_to(cache / "private-cache")
    evidence = selector_module._candidate_ci_evidence(tmp_path)
    assert evidence["amd_test_matrix.json"]["source"]["commit_sha"] == "a" * 40
    assert evidence["amd_test_matrix.json"]["summary"]["configured_definition_cases"] == 225
    assert evidence["amd_test_matrix.json"]["route_sample"][0]["definition_id"].endswith("#current-main")
    assert evidence["analytics.json"]["readable"] is False
    for private in ("secret-source", "private-agent", "private-node", "private-command", "private-raw-log", "private-cache-content"):
        assert private not in json.dumps(evidence)


@pytest.mark.parametrize("exit_code", [0, 1])
def test_early_ci_core_diagnostic_preserves_audit_outcome_and_only_safe_facts(tmp_path, exit_code):
    repo = tmp_path / "repo"
    data = repo / "data/vllm/ci"
    data.mkdir(parents=True)
    (data / "ci_health.json").write_text(json.dumps({"amd": {"latest_test_signal_build": {
        "build_number": 93523, "unique_test_groups": 225,
        "build_url": "https://buildkite.com/vllm/ci/builds/93523",
        "agent_id": "private-source-agent", "raw_log": "private-source-log",
    }}}))
    finding = {"severity": "error", "code": "matrix-health-test-group-count",
               "message": "Current matrix and health disagree token=private-token agent_id=private-agent",
               "context": {"matrix_count": 225, "health_count": 215,
                           "agent_id": "private-agent", "raw_log": "private-log"}}
    report = {"errors": [finding] * 2000 if exit_code else [],
              "degradations": [{"severity": "degradation", "code": "current-coverage-partial"}],
              "metrics": {"agent": "private-agent", "arbitrary_raw_log": "private-log"}}
    artifact = tmp_path / "early.json"
    selector_module.write_ci_core_diagnostics(repo, artifact, report, exit_code)
    result = json.loads(artifact.read_text())
    assert result["mode"] == ("blocked" if exit_code else "current")
    assert result["phase"] == "ci-core-pre-analytics"
    assert len(artifact.read_bytes()) <= selector_module.SELECTION_DIAGNOSTICS_MAX_BYTES
    assert result["candidate_evidence"]["ci_health.json"]["cohorts"]["amd"]["latest_test_signal_build"]["build_number"] == 93523
    assert result["candidate_degradations"][0]["code"] == "current-coverage-partial"
    if exit_code:
        for lane in ("candidate_errors", "final_errors"):
            assert result[lane][0]["code"] == "matrix-health-test-group-count"
            assert result[lane][0]["context"] == {"matrix_count": 225, "health_count": 215}
            assert result["retention"][lane]["source"] == 2000
            assert result["retention"][lane]["omitted"] > 0
    else:
        assert result["candidate_errors"] == result["final_errors"] == []
    for private in ("private-source-agent", "private-source-log", "private-token", "private-agent", "private-log"):
        assert private not in artifact.read_text()


def test_early_ci_core_diagnostic_handles_a_missing_json_report_without_raw_error_output(tmp_path):
    output = tmp_path / "early.json"
    selector_module.write_ci_core_diagnostics(tmp_path / "repo", output, None, 1)
    result = json.loads(output.read_text())
    assert result["mode"] == "blocked"
    assert result["candidate_errors"][0]["code"] == "ci-core-audit-report-unavailable"
    assert result["candidate_errors"][0]["context"] == {"exit_code": 1}


def test_early_ci_core_diagnostic_keeps_only_safe_current_core_collector_failures(tmp_path):
    failure = {
        "schema_version": 1, "surface": "ci_core", "collector": "collect_amd_test_matrix.py",
        "step": "AMD test matrix", "reason_class": "command-error", "exit_code": 1,
        "details": {"summary": "Frozen snapshot mismatch: expected #1000, found #1001 token=private-token agent_id=private-agent", "raw_log": "private-log"},
    }
    unrelated = {**failure, "surface": "agent_health", "step": "Unrelated collector"}
    output = tmp_path / "early.json"
    selector_module.write_ci_core_diagnostics(
        tmp_path / "repo", output, None, 1, collector_failures=[failure, unrelated],
    )
    result = json.loads(output.read_text())
    assert result["mode"] == "blocked"
    for lane in ("candidate_errors", "final_errors"):
        assert len(result[lane]) == 1
        assert result[lane][0]["code"] == "ci-core-collector-unavailable"
        assert result[lane][0]["surfaces"] == ["ci_core"]
        assert "expected #1000, found #1001" in result[lane][0]["message"]
        assert result[lane][0]["context"] == {"exit_code": 1, "reason_class": "command-error"}
    for private in ("private-token", "private-agent", "private-log", "Unrelated collector"):
        assert private not in output.read_text()


def test_early_ci_core_report_with_errors_cannot_succeed_even_if_auditor_returns_zero():
    report = {"errors": [{"severity": "error", "code": "matrix-health-build", "message": "Current build mismatch"}],
              "degradations": [], "warnings": [], "metrics": {}}
    assert selector_module.ci_core_report_exit_code(report, 0) == 1
    assert selector_module.ci_core_report_exit_code(report, 17) == 1


@pytest.mark.parametrize("report,exit_code", [
    (None, 0),
    (None, 1),
    ({"errors": [], "degradations": [], "warnings": [], "metrics": {}}, 1),
    ({"errors": [{"severity": "error", "code": "audit-check-crashed", "message": "audit_ci_core raised KeyError"}],
      "degradations": [], "warnings": [], "metrics": {}}, 3),
])
def test_early_ci_core_audit_that_cannot_judge_the_data_is_inconclusive(report, exit_code):
    """Only a real data finding may force ci_core to last-known-good."""
    assert selector_module.ci_core_report_exit_code(report, exit_code) == 3


def test_early_ci_core_crash_does_not_hide_a_real_finding():
    rows = [{"severity": "error", "code": code, "message": "m"} for code in ("audit-check-crashed", "matrix-health-build")]
    report = {"errors": rows, "degradations": [], "warnings": [], "metrics": {}}
    assert selector_module.ci_core_report_exit_code(report, 1) == 1


@pytest.mark.parametrize("relative", ["data/vllm/ci/publication_state.json", "docs/data/vllm/ci/ci_health.json", "_site/index.html"])
def test_diagnostic_output_cannot_replace_publication_state_or_site_assets(tmp_path, relative):
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_text("protected-publication-content")
    assert selector_module.main([
        "--root", str(tmp_path), "--baseline-ref", "invalid",
        "--diagnostics-output", str(target),
    ]) == 1
    assert target.read_text() == "protected-publication-content"


def test_surface_ownership_is_unique_and_covers_public_source_manifest() -> None:
    exact_owners: dict[str, str] = {}
    glob_owners: dict[str, str] = {}
    for surface, spec in SURFACE_SPECS.items():
        for path in (*spec.required_paths, *spec.optional_paths):
            assert path not in exact_owners, (
                f"{path} is owned by both {exact_owners[path]} and {surface}"
            )
            exact_owners[path] = surface
            assert surface_for_path(path) == surface
        for pattern in spec.globs:
            assert pattern not in glob_owners, (
                f"{pattern} is owned by both {glob_owners[pattern]} and {surface}"
            )
            glob_owners[pattern] = surface

    manifest = json.loads((ROOT / "config/public_data_manifest.json").read_text())
    source_contract = {
        public_manifest_ownership_path(relative)
        for key in ("required_files", "optional_files", "build_inputs")
        for relative in manifest[key]
    }
    unowned = {
        path
        for path in source_contract
        if surface_for_path(path) is None and path not in GLOBAL_DATA_PATHS
    }
    assert unowned == set()

    assert set(SOURCE_SURFACES.values()) <= set(SURFACE_SPECS)
    assert audit_module.OPERATIONS_FRESH_SOURCE_KEYS <= set(SOURCE_SURFACES)


def test_findings_route_to_source_transactions_or_every_surface() -> None:
    matrix = Finding(
        "error",
        "matrix-summary-mismatch",
        "bad matrix summary",
        "data/vllm/ci/amd_test_matrix.json",
    )
    queue_source = Finding(
        "error",
        "operations-source-timestamp",
        "queue source has no timestamp",
        "data/vllm/ci/operations_v2.json",
        {"source": "queue_timeseries"},
    )
    stale_queue_source = Finding(
        "error",
        "operations-stale-source",
        "queue source is stale",
        "data/vllm/ci/operations_v2.json",
        {"source": "queue_timeseries"},
    )
    docs = Finding(
        "error",
        "matrix-summary-mismatch",
        "frontend contract changed",
        "docs/assets/js/ops-v2.js",
    )

    assert finding_surfaces(matrix) == frozenset({"ci_core"})
    assert finding_surfaces(queue_source) == frozenset({"queue"})
    assert finding_surfaces(stale_queue_source) == frozenset({"queue"})
    assert finding_owners(docs) == frozenset()
    assert finding_surfaces(docs) == frozenset(SURFACE_SPECS)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _operations_recovery_repo(
    tmp_path: Path,
) -> tuple[Path, str, Path, dict[str, SurfaceSpec], dict[str, Path]]:
    repo = tmp_path / "repo"
    relatives = {
        "alpha": "data/alpha.json",
        "beta": "data/beta.json",
    }
    paths = {surface: repo / relative for surface, relative in relatives.items()}
    for surface, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"surface": surface, "generation": "baseline"}))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated source generation")
    baseline = _git(repo, "rev-parse", "HEAD")
    for surface, path in paths.items():
        path.write_text(json.dumps({"surface": surface, "generation": "candidate"}))
    specs = {
        surface: SurfaceSpec(required_paths=(relative,))
        for surface, relative in relatives.items()
    }
    return repo, baseline, repo / "data/publication_state.json", specs, paths


def test_operations_build_failure_restores_complete_validated_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, baseline, state_path, specs, paths = _operations_recovery_repo(tmp_path)

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return self.report

    build_attempts = 0

    def fail_candidate_once(root: Path) -> None:
        nonlocal build_attempts
        build_attempts += 1
        if build_attempts == 1:
            raise RuntimeError("candidate read model is malformed")

    monkeypatch.setattr(selector_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", fail_candidate_once)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(repo, baseline, state_path)

    assert build_attempts == 3
    assert state["mode"] == "fallback"
    assert set(state["fallback_surfaces"]) == set(specs)
    assert set(state["restored_manifest"]) == set(specs)
    assert state["final_errors"] == []
    assert state["candidate_errors"] == [
        {
            "severity": "error",
            "code": "publication-operations-build-failed",
            "message": (
                "the Operations read model could not be rebuilt during "
                "candidate source generation"
            ),
            "path": "data/vllm/ci/operations_v2.json.gz",
            "context": {
                "phase": "candidate source generation",
                "exception_type": "RuntimeError",
                "details": "candidate read model is malformed",
            },
            "surfaces": ["alpha", "beta"],
        }
    ]
    for surface, path in paths.items():
        assert json.loads(path.read_text()) == {
            "surface": surface,
            "generation": "baseline",
        }


def test_operations_build_failure_blocks_if_validated_generation_cannot_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, baseline, state_path, specs, paths = _operations_recovery_repo(tmp_path)
    secret = "super-secret-build-token"

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

    def always_fail(root: Path) -> None:
        raise RuntimeError(f"token={secret} " + ("x" * 2000))

    monkeypatch.setattr(selector_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", always_fail)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    with pytest.raises(
        RuntimeError,
        match="cannot be rebuilt from the validated baseline",
    ):
        selector_module.select_publication(repo, baseline, state_path)

    state = json.loads(state_path.read_text())
    assert state["mode"] == "blocked"
    assert set(state["fallback_surfaces"]) == set(specs)
    assert set(state["restored_manifest"]) == set(specs)
    assert state["final_errors"][0]["code"] == (
        "publication-operations-build-failed"
    )
    assert state["final_errors"][0]["context"]["phase"] == (
        "validated baseline retry"
    )
    serialized = json.dumps(state)
    assert secret not in serialized
    assert len(state["final_errors"][0]["context"]["details"]) <= 1000
    for surface, path in paths.items():
        assert json.loads(path.read_text()) == {
            "surface": surface,
            "generation": "baseline",
        }


def _write_legacy_ci_baseline(repo: Path, since: str) -> tuple[Path, dict[str, bytes]]:
    baseline_bytes: dict[str, bytes] = {}
    for relative in LEGACY_CI_SURFACE_SPEC.required_paths:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps({"selection": "baseline", "path": relative}) + "\n").encode()
        path.write_bytes(payload)
        baseline_bytes[relative] = payload
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": since,
                "baseline_ref": "0" * 40,
                "mode": "fallback",
                "degraded_surfaces": ["ci"],
                "degraded_since": {"ci": since},
                "fallback_max_age_hours": 36,
                "restored_manifest": {
                    "ci": {
                        relative: {
                            "bytes": len(payload),
                            "sha256": hashlib.sha256(payload).hexdigest(),
                        }
                        for relative, payload in baseline_bytes.items()
                    }
                },
            }
        )
    )
    return state_path, baseline_bytes


def _manifest_descriptor(payload: bytes) -> dict[str, int | str]:
    return {
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def _write_v4_queue_fallback_baseline(
    repo: Path,
    since: str,
) -> tuple[Path, dict[str, bytes]]:
    baseline_bytes: dict[str, bytes] = {}
    for relative in (
        *PRE_QUEUE_SPLIT_SURFACE_SPEC.required_paths,
        *PRE_QUEUE_SPLIT_SURFACE_SPEC.optional_paths,
    ):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps({"selection": "v4-baseline", "path": relative}) + "\n"
        ).encode()
        path.write_bytes(payload)
        baseline_bytes[relative] = payload

    state_path = repo / "data/vllm/ci/publication_state.json"
    manifest = {
        relative: _manifest_descriptor(payload)
        for relative, payload in baseline_bytes.items()
    }
    state_path.write_text(json.dumps({
        "schema_version": 2,
        "surface_contract_version": PRE_QUEUE_SPLIT_SURFACE_CONTRACT_VERSION,
        "generated_at": since,
        "baseline_ref": "0" * 40,
        "mode": "fallback",
        "degraded_surfaces": ["queue"],
        "fresh_degraded_surfaces": [],
        "fallback_surfaces": ["queue"],
        "degraded_since": {"queue": since},
        "fallback_since": {"queue": since},
        "fallback_max_age_hours": 36,
        "restored_paths": {"queue": sorted(manifest)},
        "restored_manifest": {"queue": manifest},
    }))
    return state_path, baseline_bytes


def test_refresh_only_dns_recovers_without_clearing_unrelated_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    queue_relative = "data/queue_lifecycle.json"
    dns_relative = "data/dns_failures.json"
    hotness_relative = "data/hotness.json"
    state_relative = "data/publication_state.json"
    queue_path = repo / queue_relative
    dns_path = repo / dns_relative
    hotness_path = repo / hotness_relative
    state_path = repo / state_relative
    queue_path.parent.mkdir(parents=True)
    queue_payload = b'{"generation":"queue-fallback"}\n'
    old_dns_payload = b'{"generation":"dns-fallback"}\n'
    queue_path.write_bytes(queue_payload)
    dns_path.write_bytes(old_dns_payload)
    hotness_path.write_text('{"generation":"fresh-degraded"}\n')
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    queue_failure = {
        "schema_version": 1,
        "surface": "queue_lifecycle",
        "collector": "queue-lifecycle-sync",
        "step": "Sync validated queue lifecycle aggregate",
        "reason_class": "schema-drift",
        "exit_code": 1,
        "details": {},
        "persistence_runs": 3,
        "alertable": True,
    }
    dns_failure = {
        "schema_version": 1,
        "surface": "dns_health",
        "collector": "dns-health-sync",
        "step": "Sync validated DNS health aggregate",
        "reason_class": "schema-drift",
        "exit_code": 1,
        "details": {},
        "persistence_runs": 1,
        "alertable": True,
    }
    queue_identity = selector_module._collector_failure_persistence_identity(
        queue_failure
    )
    dns_identity = selector_module._collector_failure_persistence_identity(dns_failure)
    retry_observation = {
        "kind": "published-build-active-retry",
        "surface": "ci_core",
        "pipeline": "amd",
        "build_number": 123,
        "candidate_test_signal_build_number": 122,
        "persistence_runs": 2,
        "alertable": True,
    }
    retry_identity = selector_module._upstream_retry_identity(retry_observation)
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "surface_contract_version": selector_module.SURFACE_CONTRACT_VERSION,
                "generated_at": since,
                "baseline_ref": "0" * 40,
                "mode": "mixed",
                "degraded_surfaces": [
                    "ci_hotness",
                    "dns_health",
                    "queue_lifecycle",
                ],
                "fresh_degraded_surfaces": ["ci_hotness"],
                "fallback_surfaces": ["dns_health", "queue_lifecycle"],
                "degraded_since": {
                    "ci_hotness": since,
                    "dns_health": since,
                    "queue_lifecycle": since,
                },
                "fallback_since": {
                    "dns_health": since,
                    "queue_lifecycle": since,
                },
                "fallback_max_age_hours": 36,
                "collector_failures": [dns_failure, queue_failure],
                "collector_failure_streaks": {
                    dns_identity: 1,
                    queue_identity: 3,
                },
                "collector_incident_policy": {
                    "alert": True,
                    "reason": "deterministic-or-unclassified-collector-failure",
                    "transient_persistence_runs_required": 2,
                    "max_observed_streak": 3,
                },
                "incident_policy": {
                    "alert": True,
                    "reason": "deterministic-or-unclassified-collector-failure",
                    "transient_persistence_runs_required": 2,
                    "max_observed_streak": 3,
                },
                "upstream_retry_observations": [retry_observation],
                "upstream_retry_streaks": {
                    retry_identity: 2,
                    "stale-retry-without-an-observation": 99,
                },
                "candidate_errors": [],
                "candidate_degradations": [],
                "final_errors": [],
                "final_degradations": [],
                "restored_paths": {
                    "dns_health": [dns_relative],
                    "queue_lifecycle": [queue_relative],
                },
                "restored_manifest": {
                    "dns_health": {
                        dns_relative: _manifest_descriptor(old_dns_payload),
                    },
                    "queue_lifecycle": {
                        queue_relative: _manifest_descriptor(queue_payload),
                    },
                },
            }
        )
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated mixed fallback")
    baseline = _git(repo, "rev-parse", "HEAD")
    new_dns_payload = b'{"generation":"dns-current"}\n'
    dns_path.write_bytes(new_dns_payload)

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[], degradations=[])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {
            "dns_health": SurfaceSpec(required_paths=(dns_relative,)),
            "ci_hotness": SurfaceSpec(required_paths=(hotness_relative,)),
            "ci_core": SurfaceSpec(required_paths=()),
            "queue_lifecycle": SurfaceSpec(required_paths=(queue_relative,)),
        },
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        state_path,
        refresh_only_surface="dns_health",
    )

    assert dns_path.read_bytes() == new_dns_payload
    assert queue_path.read_bytes() == queue_payload
    assert state["mode"] == "mixed"
    assert state["fresh_degraded_surfaces"] == ["ci_hotness"]
    assert state["fallback_surfaces"] == ["queue_lifecycle"]
    assert state["fallback_since"] == {"queue_lifecycle": since}
    assert state["degraded_since"] == {
        "ci_hotness": since,
        "queue_lifecycle": since,
    }
    assert state["restored_paths"] == {
        "queue_lifecycle": [queue_relative],
    }
    assert set(state["restored_manifest"]) == {"queue_lifecycle"}
    assert state["collector_failures"] == [queue_failure]
    assert state["collector_failure_streaks"] == {queue_identity: 3}
    assert state["upstream_retry_observations"] == [retry_observation]
    assert state["upstream_retry_streaks"] == {retry_identity: 2}


def test_refresh_only_transient_target_failure_cannot_suppress_preserved_incident(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    dns_relative = "data/dns_failures.json"
    queue_relative = "data/queue_lifecycle.json"
    state_relative = "data/publication_state.json"
    dns_path = repo / dns_relative
    queue_path = repo / queue_relative
    state_path = repo / state_relative
    dns_path.parent.mkdir(parents=True)
    dns_payload = b'{"generation":"dns-baseline"}\n'
    queue_payload = b'{"generation":"queue-fallback"}\n'
    dns_path.write_bytes(dns_payload)
    queue_path.write_bytes(queue_payload)
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    queue_failure = {
        "schema_version": 1,
        "surface": "queue_lifecycle",
        "collector": "queue-lifecycle-sync",
        "step": "Sync validated queue lifecycle aggregate",
        "reason_class": "schema-drift",
        "exit_code": 1,
        "details": {},
        "persistence_runs": 3,
        "alertable": True,
    }
    queue_identity = selector_module._collector_failure_persistence_identity(
        queue_failure
    )
    preserved_policy = {
        "alert": True,
        "reason": "deterministic-or-unclassified-collector-failure",
        "transient_persistence_runs_required": 2,
        "max_observed_streak": 3,
    }
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "surface_contract_version": selector_module.SURFACE_CONTRACT_VERSION,
                "generated_at": since,
                "baseline_ref": "0" * 40,
                "mode": "fallback",
                "degraded_surfaces": ["queue_lifecycle"],
                "fresh_degraded_surfaces": [],
                "fallback_surfaces": ["queue_lifecycle"],
                "degraded_since": {"queue_lifecycle": since},
                "fallback_since": {"queue_lifecycle": since},
                "fallback_max_age_hours": 36,
                "collector_failures": [queue_failure],
                "collector_failure_streaks": {queue_identity: 3},
                "collector_incident_policy": preserved_policy,
                "incident_policy": preserved_policy,
                "upstream_retry_observations": [],
                "upstream_retry_streaks": {},
                "candidate_errors": [],
                "candidate_degradations": [],
                "final_errors": [],
                "final_degradations": [],
                "restored_paths": {"queue_lifecycle": [queue_relative]},
                "restored_manifest": {
                    "queue_lifecycle": {
                        queue_relative: _manifest_descriptor(queue_payload),
                    }
                },
            }
        )
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated queue fallback")
    baseline = _git(repo, "rev-parse", "HEAD")

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[], degradations=[])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {
            "dns_health": SurfaceSpec(required_paths=(dns_relative,)),
            "queue_lifecycle": SurfaceSpec(required_paths=(queue_relative,)),
        },
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    output = tmp_path / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    dns_failure = {
        "schema_version": 1,
        "surface": "dns_health",
        "collector": "dns-health-sync",
        "step": "Sync validated DNS health aggregate",
        "reason_class": "timeout",
        "exit_code": 1,
        "details": {},
    }
    dns_identity = selector_module._collector_failure_persistence_identity(
        dns_failure
    )

    state = selector_module.select_publication(
        repo,
        baseline,
        state_path,
        collector_failures=[dns_failure],
        refresh_only_surface="dns_health",
    )

    assert state["fallback_surfaces"] == ["dns_health", "queue_lifecycle"]
    assert state["fallback_since"]["queue_lifecycle"] == since
    assert state["degraded_since"]["queue_lifecycle"] == since
    assert state["collector_failure_streaks"] == {
        dns_identity: 1,
        queue_identity: 3,
    }
    assert state["collector_incident_policy"]["alert"] is True
    assert state["collector_incident_policy"]["max_observed_streak"] == 3
    assert state["incident_policy"]["alert"] is True
    assert state["incident_policy"]["max_observed_streak"] == 3
    assert "alertable_degradation=true" in output.read_text()
    assert "transient_alert_suppressed=false" in output.read_text()


def test_refresh_only_rejects_an_unrelated_candidate_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    queue_relative = "data/queue_lifecycle.json"
    dns_relative = "data/dns_failures.json"
    state_relative = "data/publication_state.json"
    for relative in (queue_relative, dns_relative):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"generation":"baseline"}\n')
    state_path = repo / state_relative
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "surface_contract_version": selector_module.SURFACE_CONTRACT_VERSION,
                "generated_at": "2026-09-01T00:00:00Z",
                "baseline_ref": "0" * 40,
                "mode": "current",
                "degraded_surfaces": [],
                "fresh_degraded_surfaces": [],
                "fallback_surfaces": [],
                "degraded_since": {},
                "fallback_since": {},
                "fallback_max_age_hours": 36,
                "restored_paths": {},
                "restored_manifest": {},
            }
        )
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated current publication")
    baseline = _git(repo, "rev-parse", "HEAD")
    (repo / dns_relative).write_text('{"generation":"dns-current"}\n')
    (repo / queue_relative).write_text('{"generation":"queue-unexpected"}\n')
    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {
            "dns_health": SurfaceSpec(required_paths=(dns_relative,)),
            "queue_lifecycle": SurfaceSpec(required_paths=(queue_relative,)),
        },
    )

    with pytest.raises(RuntimeError, match="changed non-target paths"):
        selector_module.select_publication(
            repo,
            baseline,
            state_path,
            refresh_only_surface="dns_health",
        )


def _refresh_only_candidate_repo(tmp_path: Path) -> tuple[Path, str, str, str]:
    repo = tmp_path / "repo"
    dns_relative = "data/dns_failures.json"
    queue_relative = "data/queue_lifecycle.json"
    for relative in (dns_relative, queue_relative):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"generation":"baseline"}\n')
    policy = repo / "config/dashboard_state.json"
    policy.parent.mkdir(parents=True)
    policy.write_text(json.dumps({"generated_roots": ["data", "dashboards", "README.md"]}))
    source = repo / "scripts/collector.py"
    source.parent.mkdir(parents=True)
    source.write_text('VERSION = "baseline"\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated dashboard baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text('VERSION = "candidate"\n')
    _git(repo, "add", "scripts/collector.py")
    _git(repo, "commit", "-m", "legitimate candidate code change")
    candidate = _git(repo, "rev-parse", "HEAD")
    return repo, baseline, candidate, dns_relative


def test_refresh_only_candidate_code_ref_allows_legitimate_source_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, baseline, candidate, dns_relative = _refresh_only_candidate_repo(tmp_path)
    (repo / dns_relative).write_text('{"generation":"candidate"}\n')
    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {
            "dns_health": SurfaceSpec(required_paths=(dns_relative,)),
            "queue_lifecycle": SurfaceSpec(
                required_paths=("data/queue_lifecycle.json",)
            ),
        },
    )

    selector_module._validate_refresh_only_candidate(
        repo,
        baseline,
        "dns_health",
        candidate,
    )


def test_refresh_only_candidate_code_ref_still_anchors_generated_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, baseline, _, dns_relative = _refresh_only_candidate_repo(tmp_path)
    queue_relative = "data/queue_lifecycle.json"
    (repo / queue_relative).write_text('{"generation":"candidate-code"}\n')
    _git(repo, "add", queue_relative)
    _git(repo, "commit", "-m", "candidate contains unrelated generated data")
    candidate = _git(repo, "rev-parse", "HEAD")
    (repo / dns_relative).write_text('{"generation":"candidate"}\n')
    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {
            "dns_health": SurfaceSpec(required_paths=(dns_relative,)),
            "queue_lifecycle": SurfaceSpec(required_paths=(queue_relative,)),
        },
    )

    with pytest.raises(RuntimeError, match="data/queue_lifecycle.json"):
        selector_module._validate_refresh_only_candidate(
            repo,
            baseline,
            "dns_health",
            candidate,
        )


def test_refresh_only_ignores_code_authored_state_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restored README/dashboards differ from an old state without blocking a refresh."""
    repo, _, _, dns_relative = _refresh_only_candidate_repo(tmp_path)
    (repo / "dashboards").mkdir()
    (repo / "dashboards/pr-tracker.md").write_text("generated by old code\n")
    (repo / "README.md").write_text("generated readme\n")
    _git(repo, "add", "dashboards", "README.md")
    _git(repo, "commit", "-m", "old validated state")
    baseline = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "-q", "dashboards/pr-tracker.md")
    (repo / "dashboards").mkdir(exist_ok=True)
    (repo / "dashboards/guide.md").write_text("authored guide\n")
    (repo / "README.md").write_text("authored readme\n")
    _git(repo, "add", "dashboards", "README.md")
    _git(repo, "commit", "-m", "code without generated markdown")
    candidate = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "--detach", baseline)
    (repo / "dashboards/pr-tracker.md").unlink()
    _git(repo, "restore", f"--source={candidate}", "--worktree", "--", "dashboards", "README.md")
    (repo / dns_relative).write_text('{"generation":"candidate"}\n')
    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {
            "dns_health": SurfaceSpec(required_paths=(dns_relative,)),
            "queue": SurfaceSpec(required_paths=("data/queue_lifecycle.json",)),
        },
    )

    selector_module._validate_refresh_only_candidate(repo, baseline, "dns_health", candidate)
    with pytest.raises(RuntimeError, match=dns_relative):
        selector_module._validate_refresh_only_candidate(repo, baseline, "queue", candidate)


def test_refresh_only_without_candidate_code_ref_keeps_legacy_comparison(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, baseline, _, dns_relative = _refresh_only_candidate_repo(tmp_path)
    (repo / dns_relative).write_text('{"generation":"candidate"}\n')
    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {"dns_health": SurfaceSpec(required_paths=(dns_relative,))},
    )

    with pytest.raises(RuntimeError, match="scripts/collector.py"):
        selector_module._validate_refresh_only_candidate(
            repo,
            baseline,
            "dns_health",
        )


@pytest.mark.parametrize("surface", ["queue", "dns_health"])
def test_refresh_only_keeps_the_state_registry_or_restores_the_code_seed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
) -> None:
    repo, baseline, _, dns_relative = _refresh_only_candidate_repo(tmp_path)
    registry_path = repo / selector_module.REGISTRY_RELATIVE_PATH
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    seed = (ROOT / "tests/vllm/fixtures/amd_queue_registry.json").read_text()
    registry_path.write_text(seed)
    _git(repo, "add", selector_module.REGISTRY_RELATIVE_PATH)
    _git(repo, "commit", "-m", "registry seed")
    seeded = _git(repo, "rev-parse", "HEAD")
    targets = {"dns_health": dns_relative, "queue": "data/queue_lifecycle.json"}
    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {name: SurfaceSpec(required_paths=(path,)) for name, path in targets.items()},
    )
    (repo / targets[surface]).write_text('{"generation":"candidate"}\n')

    for state in (seeded, baseline):
        selector_module._validate_refresh_only_candidate(repo, state, surface, seeded)

    refreshed = json.loads(seed)
    refreshed["source"]["fetched_at"] = "2026-11-04T00:00:00Z"
    registry_path.write_text(json.dumps(refreshed, indent=2) + "\n")
    for state in (seeded, baseline):
        with pytest.raises(RuntimeError, match="amd_queue_registry.json"):
            selector_module._validate_refresh_only_candidate(repo, state, surface, seeded)

    outside = tmp_path / "outside.json"
    outside.write_text(seed)
    registry_path.unlink()
    registry_path.symlink_to(outside)
    with pytest.raises(RuntimeError, match="amd_queue_registry.json"):
        selector_module._validate_refresh_only_candidate(repo, baseline, surface, seeded)


def test_selector_cli_accepts_candidate_code_ref() -> None:
    args = selector_module.parse_args([
        "--baseline-ref",
        "a" * 40,
        "--candidate-code-ref",
        "b" * 40,
    ])

    assert args.candidate_code_ref == "b" * 40


def test_refresh_only_unknown_finding_publishes_the_baseline_instead_of_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    dns_relative = "data/dns_failures.json"
    state_path = repo / "data/publication_state.json"
    dns_path = repo / dns_relative
    dns_path.parent.mkdir(parents=True)
    dns_path.write_text('{"generation":"baseline"}\n')
    state_path.write_text(json.dumps(_current_state_payload()))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated current publication")
    baseline = _git(repo, "rev-parse", "HEAD")
    dns_path.write_text('{"generation":"candidate"}\n')

    unknown = Finding(
        "error",
        "brand-new-audit-code",
        "full audit found an invariant failure nothing owns",
        "data/unowned.json",
    )

    class UnattributedAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[unknown], degradations=[])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {"dns_health": SurfaceSpec(required_paths=(dns_relative,))},
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", UnattributedAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))

    state = selector_module.select_publication(
        repo,
        baseline,
        state_path,
        refresh_only_surface="dns_health",
    )

    assert state["mode"] == "fallback"
    assert state["fallback_surfaces"] == ["dns_health"]
    assert state["final_errors"] == []
    assert [record["code"] for record in state["final_degradations"]] == ["brand-new-audit-code"]
    assert state["final_degradations"][0]["context"]["tolerated"] is True
    assert json.loads(dns_path.read_text()) == {"generation": "baseline"}
    assert _outputs(outputs)["blocked"] == "false"


def _write_v2_agent_health_baseline(repo: Path, since: str) -> tuple[Path, str, str]:
    surface = "agent_health"
    source_relative = "data/vllm/ci/agent_health.json"
    ledger_relative = AGENT_HEALTH_WATCHER_STATE_PATHS[0]
    source = repo / source_relative
    ledger = repo / ledger_relative
    source.parent.mkdir(parents=True, exist_ok=True)
    source_payload = b'{"selection":"baseline"}\n'
    ledger_payload = b'{"active":{"old":true}}\n'
    source.write_bytes(source_payload)
    ledger.write_bytes(ledger_payload)
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "generated_at": since,
                "baseline_ref": "0" * 40,
                "mode": "fallback",
                "degraded_surfaces": [surface],
                "fresh_degraded_surfaces": [],
                "fallback_surfaces": [surface],
                "degraded_since": {surface: since},
                "fallback_since": {surface: since},
                "fallback_max_age_hours": 36,
                "restored_paths": {
                    surface: [source_relative, ledger_relative],
                },
                "restored_manifest": {
                    surface: {
                        source_relative: _manifest_descriptor(source_payload),
                        ledger_relative: _manifest_descriptor(ledger_payload),
                    }
                },
            }
        )
    )
    return state_path, source_relative, ledger_relative


def test_restore_surface_restores_exact_and_globbed_files_atomically(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    history = repo / "data/history"
    history.mkdir(parents=True)
    exact = repo / "data/current.json"
    optional = repo / "data/retention.json"
    retained = history / "retained.jsonl"
    exact.write_text('{"version":"baseline"}\n')
    optional.write_text('{"floor":"baseline"}\n')
    retained.write_text('{"row":"baseline"}\n')

    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")

    exact.write_text('{"version":"candidate"}\n')
    optional.write_text('{"floor":"candidate"}\n')
    retained.write_text('{"row":"candidate"}\n')
    candidate_only = history / "candidate-only.jsonl"
    candidate_only.write_text('{"row":"candidate-only"}\n')

    restored = restore_surface(
        repo,
        baseline,
        SurfaceSpec(
            required_paths=("data/current.json",),
            optional_paths=("data/retention.json",),
            globs=("data/history/*.jsonl",),
        ),
    )

    assert exact.read_text() == '{"version":"baseline"}\n'
    assert optional.read_text() == '{"floor":"baseline"}\n'
    assert retained.read_text() == '{"row":"baseline"}\n'
    assert not candidate_only.exists()
    assert restored == [
        "data/current.json",
        "data/history/retained.jsonl",
        "data/retention.json",
    ]


def test_restore_surface_preflights_every_required_file_before_mutating(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    history = repo / "data/history"
    history.mkdir(parents=True)
    existing = repo / "data/existing.json"
    retained = history / "retained.jsonl"
    existing.write_text('{"version":"baseline"}\n')
    retained.write_text('{"row":"baseline"}\n')

    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "incomplete validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")

    missing = repo / "data/missing.json"
    candidate_only = history / "candidate-only.jsonl"
    existing.write_text('{"version":"candidate"}\n')
    missing.write_text('{"version":"candidate-only"}\n')
    retained.write_text('{"row":"candidate"}\n')
    candidate_only.write_text('{"row":"candidate-only"}\n')
    candidate_contents = {
        path: path.read_bytes()
        for path in (existing, missing, retained, candidate_only)
    }

    with pytest.raises(RuntimeError, match="missing required publication path"):
        restore_surface(
            repo,
            baseline,
            SurfaceSpec(
                required_paths=("data/existing.json", "data/missing.json"),
                globs=("data/history/*.jsonl",),
            ),
        )

    assert {
        path: path.read_bytes()
        for path in (existing, missing, retained, candidate_only)
    } == candidate_contents


def test_forced_degraded_surface_restores_a_clean_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    source = repo / "data/source.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"version":"baseline"}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text('{"version":"candidate"}\n')

    audit_runs: list[bool] = []

    class CleanAudit:
        def __init__(self, *args, allow_publication_fallback: bool, **kwargs):
            audit_runs.append(allow_publication_fallback)

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[])

        def audit_publication_surface_files(self) -> None:
            self.report = SimpleNamespace(errors=[])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/source.json",))},
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "publication-state.json",
        forced_degraded=("ci",),
    )

    assert source.read_text() == '{"version":"baseline"}\n'
    assert state["schema_version"] == 2
    assert state["mode"] == "fallback"
    assert state["degraded_surfaces"] == ["ci"]
    assert state["fresh_degraded_surfaces"] == []
    assert state["fallback_surfaces"] == ["ci"]
    assert set(state["degraded_since"]) == {"ci"}
    assert set(state["fallback_since"]) == {"ci"}
    assert set(state["restored_manifest"]) == {"ci"}
    assert state["candidate_errors"][0]["code"] == "publication-collector-failed"
    assert audit_runs == [False, True, True]


@pytest.mark.parametrize("degraded", [False, True], ids=["pending", "degraded"])
def test_selector_records_pending_surfaces_that_nothing_degraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    degraded: bool,
) -> None:
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    (repo / "data/README").write_text("baseline\n")
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    path = "data/vllm/ci/docker_builds.json"
    pending = Finding("warning", surfaces_module.DOCKER_BUILDS_PENDING_CODE, "pending", path)
    stalled = Finding("degradation", "docker-builds-not-collected", "stalled", path)

    class BootstrapAudit:
        def __init__(self, *args, **kwargs):
            self.report = audit_module.AuditReport(
                findings=[pending, stalled] if degraded else [pending]
            )

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self):
            return self.report

    monkeypatch.setattr(selector_module, "DashboardAudit", BootstrapAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(repo, baseline, repo / "publication-state.json")

    if degraded:
        assert state["mode"] == "degraded"
        assert "pending_surfaces" not in state
    else:
        assert state["mode"] == "current"
        assert state["degraded_surfaces"] == []
        assert state["pending_surfaces"] == ["docker_builds"]


def test_collector_failure_jsonl_is_typed_bounded_and_secret_safe(
    tmp_path: Path,
) -> None:
    path = tmp_path / "collector-failures.jsonl"
    path.write_text(
        json.dumps({
            "schema_version": 1,
            "surface": "ci_analytics",
            "collector": "collect_analytics.py",
            "step": "Collect CI analytics",
            "reason_class": "payload-budget",
            "exit_code": 1,
            "details": {
                "summary": (
                    "token=do-not-publish https://buildkite.example/failure "
                    "payload exceeds budget"
                ),
                "observed_bytes": 99_219_601,
                "max_bytes": 94_371_840,
                "component_bytes": {
                    "ci": {
                        "bytes": 80_000_000,
                        "components": {
                            "all_main_reliability": 54_500_000,
                        },
                    },
                },
            },
        })
        + "\n"
    )

    [record] = load_collector_failures(path)

    assert record["collector"] == "collect_analytics.py"
    assert record["step"] == "Collect CI analytics"
    assert record["reason_class"] == "payload-budget"
    assert record["details"]["observed_bytes"] == 99_219_601
    assert record["details"]["component_bytes"]["ci"]["components"] == {
        "all_main_reliability": 54_500_000,
    }
    assert "do-not-publish" not in record["details"]["summary"]
    assert "buildkite.example" not in record["details"]["summary"]


@pytest.mark.parametrize(
    ("reason_class", "expected_alertable"),
    (
        ("payload-budget", True),
        ("timeout", False),
    ),
)
def test_typed_analytics_failure_restores_only_analytics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason_class: str,
    expected_alertable: bool,
) -> None:
    repo = tmp_path / "repo"
    paths = {
        "ci_core": repo / "data/core.json",
        "ci_analytics": repo / "data/analytics.json",
        "ci_gating": repo / "data/gating.json",
    }
    for surface, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"surface": surface, "version": "baseline"}))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated split baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    for surface, path in paths.items():
        path.write_text(json.dumps({"surface": surface, "version": "candidate"}))

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[], degradations=[])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {
            surface: SurfaceSpec(
                required_paths=(path.relative_to(repo).as_posix(),)
            )
            for surface, path in paths.items()
        },
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    output = tmp_path / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "publication-state.json",
        collector_failures=({
            "schema_version": 1,
            "surface": "ci_analytics",
            "collector": "collect_analytics.py",
            "step": "Collect CI analytics",
            "reason_class": reason_class,
            "exit_code": 1,
            "details": {
                "observed_bytes": 99_219_601,
                "max_bytes": 94_371_840,
            },
        },),
    )

    assert json.loads(paths["ci_analytics"].read_text())["version"] == "baseline"
    assert json.loads(paths["ci_core"].read_text())["version"] == "candidate"
    assert json.loads(paths["ci_gating"].read_text())["version"] == "candidate"
    assert state["fallback_surfaces"] == ["ci_analytics"]
    assert state["collector_incident_policy"]["alert"] is expected_alertable
    assert state["collector_failures"][0]["alertable"] is expected_alertable
    finding = state["candidate_errors"][0]
    assert finding["context"]["collector"] == "collect_analytics.py"
    assert finding["context"]["reason_class"] == reason_class
    assert finding["context"]["alertable"] is expected_alertable
    expected_output = (
        "alertable_degradation=true"
        if expected_alertable
        else "alertable_degradation=false"
    )
    assert expected_output in output.read_text()


@pytest.mark.parametrize(
    ("fallback_surface", "advanced_surface"),
    (
        ("ci_analytics", "ci_core"),
        ("ci_core", "ci_analytics"),
    ),
)
def test_selector_keeps_attested_analytics_core_build_skew_isolated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fallback_surface: str,
    advanced_surface: str,
) -> None:
    repo = tmp_path / "repo"
    relative_paths = {
        "ci_analytics": "data/vllm/ci/analytics.json",
        "ci_core": "data/vllm/ci/amd_test_matrix.json",
    }
    paths = {
        surface: repo / relative
        for surface, relative in relative_paths.items()
    }
    for surface, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"surface": surface, "build": 100}))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated split build baseline")
    baseline = _git(repo, "rev-parse", "HEAD")

    for surface, path in paths.items():
        build = 101 if surface == advanced_surface else 100
        path.write_text(json.dumps({"surface": surface, "build": build}))

    specs = {
        surface: SurfaceSpec(required_paths=(relative_paths[surface],))
        for surface in relative_paths
    }
    audit_runs: list[tuple[bool, list[str], list[str]]] = []

    class BuildAlignmentAudit(DashboardAudit):
        def __init__(self, *args, allow_publication_fallback: bool, **kwargs):
            super().__init__(
                *args,
                allow_publication_fallback=allow_publication_fallback,
                **kwargs,
            )
            self._allow_fallback = allow_publication_fallback

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self):
            analytics_build = self.load_json(
                relative_paths["ci_analytics"], {}
            ).get("build")
            core_build = self.load_json(
                relative_paths["ci_core"], {}
            ).get("build")
            if analytics_build != core_build:
                self.report_cross_surface_build_mismatch(
                    "matrix-analytics-build",
                    (
                        f"matrix source build #{core_build} does not match "
                        f"analytics AMD latest #{analytics_build}"
                    ),
                    relative_paths["ci_core"],
                    left_surface="ci_core",
                    left_build=core_build,
                    right_surface="ci_analytics",
                    right_build=analytics_build,
                )
            audit_runs.append((
                self._allow_fallback,
                [finding.code for finding in self.report.errors],
                [finding.code for finding in self.report.warnings],
            ))
            return self.report

    monkeypatch.setattr(selector_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(audit_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(surfaces_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", BuildAlignmentAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "data/vllm/ci/publication_state.json",
        forced_degraded=(fallback_surface,),
    )

    assert state["mode"] == "fallback"
    assert state["fallback_surfaces"] == [fallback_surface]
    assert state["final_errors"] == []
    assert json.loads(paths[fallback_surface].read_text())["build"] == 100
    assert json.loads(paths[advanced_surface].read_text())["build"] == 101
    assert audit_runs == [
        (
            True,
            [],
            ["matrix-analytics-build-fallback-skew"],
        ),
        (
            True,
            [],
            ["matrix-analytics-build-fallback-skew"],
        ),
    ]


def test_selector_expands_fallback_until_retry_cohort_is_consistent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    relative_paths = {
        "ci_core": "data/vllm/ci/amd_test_matrix.json",
        "ci_analytics": "data/vllm/ci/analytics.json",
    }
    paths = {
        surface: repo / relative
        for surface, relative in relative_paths.items()
    }
    for surface, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"surface": surface, "build": 101}))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated retry cohort")
    baseline = _git(repo, "rev-parse", "HEAD")

    for surface, path in paths.items():
        path.write_text(json.dumps({"surface": surface, "build": 100}))

    specs = {
        surface: SurfaceSpec(required_paths=(relative_paths[surface],))
        for surface in relative_paths
    }
    audit_runs: list[bool] = []

    class RetryCohortAudit:
        def __init__(self, *args, allow_publication_fallback: bool, **kwargs):
            self._allow_fallback = allow_publication_fallback
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            audit_runs.append(self._allow_fallback)
            if len(audit_runs) == 1:
                errors = [
                    Finding(
                        "error",
                        "operations-stale-source",
                        "AMD test signal became stale while a retry was running",
                        "data/vllm/ci/operations_v2.json",
                        {"source": "amd_test_signal"},
                    )
                ]
            elif len(audit_runs) == 2:
                errors = [
                    Finding(
                        "error",
                        "matrix-analytics-build",
                        "restored matrix is newer than current analytics",
                        relative_paths["ci_core"],
                    ),
                    Finding(
                        "error",
                        "analytics-jsonl-build-mismatch",
                        "current analytics is older than the restored CI ledger",
                        relative_paths["ci_analytics"],
                    ),
                ]
            else:
                errors = []
            return SimpleNamespace(errors=errors, degradations=[])

    monkeypatch.setattr(selector_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(audit_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(surfaces_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", RetryCohortAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "data/vllm/ci/publication_state.json",
    )

    assert state["mode"] == "fallback"
    assert state["fallback_surfaces"] == ["ci_analytics", "ci_core"]
    assert state["final_errors"] == []
    assert {
        surface: json.loads(path.read_text())["build"]
        for surface, path in paths.items()
    } == {"ci_core": 101, "ci_analytics": 101}
    assert audit_runs == [False, True, True]


def test_selector_fails_closed_when_the_audit_rejects_an_unavailable_surface(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    relative = "data/vllm/ci/amd_test_matrix.json"
    source = repo / relative
    source.parent.mkdir(parents=True)
    source.write_text('{"build":101}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated core cohort")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text('{"build":100}\n')

    specs = {"ci_core": SurfaceSpec(required_paths=(relative,))}
    audit_runs: list[bool] = []

    class NoProgressAudit:
        def __init__(self, *args, allow_publication_fallback: bool, **kwargs):
            self._allow_fallback = allow_publication_fallback
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            audit_runs.append(self._allow_fallback)
            if len(audit_runs) == 1:
                error = Finding(
                    "error",
                    "operations-stale-source",
                    "AMD test signal is stale",
                    "data/vllm/ci/operations_v2.json",
                    {"source": "amd_test_signal"},
                )
            else:
                error = Finding(
                    "error",
                    "matrix-summary-mismatch",
                    "restoring CI core did not repair its invariant",
                    relative,
                )
            return SimpleNamespace(errors=[error], degradations=[])

    monkeypatch.setattr(selector_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(audit_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(surfaces_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", NoProgressAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    state_path = repo / "data/vllm/ci/publication_state.json"

    with pytest.raises(
        RuntimeError,
        match="last-known-good surface selection still fails",
    ):
        selector_module.select_publication(repo, baseline, state_path)

    state = json.loads(state_path.read_text())
    assert state["mode"] == "blocked"
    assert state["fallback_surfaces"] == ["ci_core"]
    assert state["unavailable_surfaces"] == ["ci_core"]
    assert state["final_errors"][0]["code"] == "matrix-summary-mismatch"
    assert json.loads(source.read_text())["build"] == 101
    assert audit_runs == [False, True, True]


AGENT_HEALTH_RELATIVE = "data/vllm/ci/agent_health.json"
QUEUE_JOBS_RELATIVE = "data/vllm/ci/queue_jobs.json"
INCIDENT_CODES = (
    "operations-agent-health-accounting",
    "operations-agent-health-infra-flag",
    "operations-agent-health-started-coverage",
)


def _current_state_payload() -> dict:
    return {
        "schema_version": 2,
        "surface_contract_version": selector_module.SURFACE_CONTRACT_VERSION,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "baseline_ref": "0" * 40,
        "mode": "current",
        "degraded_surfaces": [],
        "fresh_degraded_surfaces": [],
        "fallback_surfaces": [],
        "degraded_since": {},
        "fallback_since": {},
        "fallback_max_age_hours": 36,
        "restored_paths": {},
        "restored_manifest": {},
    }


def _agent_health_contract_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    baseline_contract: str,
    extra_findings: Sequence[Finding] = (),
    accepted_contracts: Collection[str] = frozenset({"current"}),
) -> tuple[Path, str, Path, list[str]]:
    """Agent health plus live queue, audited by a producer-contract check.

    The audit fake inherits the real attested-state validation and the real
    unavailable-surface acceptance; only the data checks are scripted.
    """
    repo = tmp_path / "repo"
    agent_health = repo / AGENT_HEALTH_RELATIVE
    agent_health.parent.mkdir(parents=True)
    agent_health.write_text(json.dumps({"contract": baseline_contract}) + "\n")
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"baseline"}\n')
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.write_text(json.dumps(_current_state_payload()))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated publication")
    baseline = _git(repo, "rev-parse", "HEAD")

    specs = {
        "agent_health": SurfaceSpec(required_paths=(AGENT_HEALTH_RELATIVE,)),
        "queue": SurfaceSpec(required_paths=(QUEUE_JOBS_RELATIVE,)),
    }
    audit_runs: list[str] = []

    class ProducerContractAudit(DashboardAudit):
        def audit_publication_surface_files(self) -> None:
            return None

        def run(self):
            self.fallback_surfaces()
            audit_runs.append("run")
            contract = json.loads((self.root / AGENT_HEALTH_RELATIVE).read_text())
            if contract["contract"] not in accepted_contracts:
                for code in INCIDENT_CODES:
                    self.error(
                        code,
                        "agent-health rows predate the attribution contract",
                        "data/vllm/ci/operations_v2.json",
                    )
            self.report.findings.extend(
                Finding(f.severity, f.code, f.message, f.path, dict(f.context))
                for f in extra_findings
            )
            self.accept_unavailable_surfaces()
            return self.report

    for module in (selector_module, audit_module, surfaces_module):
        monkeypatch.setattr(module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", ProducerContractAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    return repo, baseline, state_path, audit_runs


def _outputs(path: Path) -> dict[str, str]:
    return dict(
        line.split("=", 1) for line in path.read_text().splitlines() if "=" in line
    )


def test_queue_reconcile_publishes_with_old_contract_agent_health_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, baseline, state_path, audit_runs = _agent_health_contract_repo(
        tmp_path, monkeypatch, baseline_contract="old"
    )
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"candidate"}\n')
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))

    state = selector_module.select_publication(
        repo, baseline, state_path, refresh_only_surface="queue"
    )

    assert state["mode"] == "fallback"
    assert state["fallback_surfaces"] == ["agent_health"]
    assert state["unavailable_surfaces"] == ["agent_health"]
    assert state["unavailable_reasons"] == {
        "agent_health": {
            "reason": "candidate-and-last-known-good-failed",
            "codes": list(INCIDENT_CODES),
        }
    }
    assert set(state["unavailable_since"]) == {"agent_health"}
    assert state["final_errors"] == []
    assert {record["code"] for record in state["final_degradations"]} == set(INCIDENT_CODES)
    assert all(
        record["context"]["unavailable_surfaces"] == ["agent_health"]
        for record in state["final_degradations"]
    )
    assert json.loads((repo / QUEUE_JOBS_RELATIVE).read_text()) == {"generation": "candidate"}
    assert json.loads(state_path.read_text())["unavailable_surfaces"] == ["agent_health"]
    emitted = _outputs(outputs)
    assert emitted["blocked"] == "false"
    assert emitted["unavailable_surfaces"] == "agent_health"
    assert emitted["collection_required"] == "true"
    assert audit_runs == ["run", "run", "run"]

    # The next reconciliation carries the declaration and its clock forward
    # without requesting another collection.
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "published with agent health unavailable")
    next_baseline = _git(repo, "rev-parse", "HEAD")
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"next"}\n')
    outputs.write_text("")

    carried = selector_module.select_publication(
        repo, next_baseline, state_path, refresh_only_surface="queue"
    )

    assert carried["unavailable_surfaces"] == ["agent_health"]
    assert carried["unavailable_since"] == state["unavailable_since"]
    assert carried["fallback_since"] == state["fallback_since"]
    assert _outputs(outputs)["collection_required"] == "false"


@pytest.mark.parametrize("refresh_only_surface", [None, "agent_health"])
def test_unavailable_surface_is_readmitted_when_its_fresh_candidate_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refresh_only_surface: str | None,
) -> None:
    """A clean candidate must not inherit the baseline's unavailable declaration.

    The Operations builder nulls the clocks of surfaces that the on-disk
    publication state declares unavailable, while the candidate audit does not
    accept that declaration. A stale baseline state left on disk therefore
    turned fresh data into `operations-source-timestamp` errors and kept the
    surface unavailable on every run.
    """
    from vllm import build_operations_snapshot as operations

    repo = tmp_path / "repo"
    state_path = _write_unavailable_agent_health(
        repo, since="2026-01-01T00:00:00Z", payload=b'{"contract":"old"}\n'
    )
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"baseline"}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "published with agent health unavailable")
    baseline = _git(repo, "rev-parse", "HEAD")
    (repo / AGENT_HEALTH_RELATIVE).write_text('{"contract":"current"}\n')
    operations_path = repo / "data/vllm/ci/operations_v2.json"

    def rebuild_operations(root: Path) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sources = {"agent_health": {"timestamp": now, "timestamp_source": "generated_at"}}
        operations._apply_unavailable_publication(sources, operations_path.parent)
        operations_path.write_text(json.dumps({
            "schema_version": 2,
            "hardware_scope": "amd_mi_gpu",
            "generated_at": now,
            "sources": sources,
        }))

    class OperationsClockAudit(DashboardAudit):
        def audit_publication_surface_files(self) -> None:
            return None

        def run(self):
            self.fallback_surfaces()
            self.audit_operations_v2()
            self.report.findings[:] = [
                finding for finding in self.report.findings
                if finding.context.get("source") == "agent_health"
            ]
            self.accept_unavailable_surfaces()
            return self.report

    specs = {
        "agent_health": SurfaceSpec(required_paths=(AGENT_HEALTH_RELATIVE,)),
        "queue": SurfaceSpec(required_paths=(QUEUE_JOBS_RELATIVE,)),
    }
    for module in (selector_module, audit_module, surfaces_module):
        monkeypatch.setattr(module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", OperationsClockAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", rebuild_operations)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo, baseline, state_path, refresh_only_surface=refresh_only_surface
    )

    assert state["candidate_errors"] == []
    assert state["mode"] == "current"
    assert state["fallback_surfaces"] == []
    assert "unavailable_surfaces" not in state
    assert json.loads((repo / AGENT_HEALTH_RELATIVE).read_text()) == {"contract": "current"}
    assert json.loads(operations_path.read_text())["sources"]["agent_health"]["timestamp"]


def test_carried_unavailable_declaration_tracks_the_current_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra: list[Finding] = []
    accepted = {"current"}
    repo, baseline, state_path, _ = _agent_health_contract_repo(
        tmp_path,
        monkeypatch,
        baseline_contract="old",
        extra_findings=extra,
        accepted_contracts=accepted,
    )
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))

    def queue_run(generation: str) -> dict:
        nonlocal baseline
        (repo / QUEUE_JOBS_RELATIVE).write_text(json.dumps({"generation": generation}) + "\n")
        outputs.write_text("")
        state = selector_module.select_publication(
            repo, baseline, state_path, refresh_only_surface="queue"
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"published {generation}")
        baseline = _git(repo, "rev-parse", "HEAD")
        return state

    first = queue_run("first")
    assert first["unavailable_reasons"]["agent_health"]["codes"] == list(INCIDENT_CODES)

    # A new defect on the unavailable surface is declared, never hidden.
    new_code = "operations-agent-health-options"
    extra.append(Finding(
        "error", new_code, "options drifted", "data/vllm/ci/operations_v2.json"
    ))
    second = queue_run("second")
    assert second["unavailable_reasons"]["agent_health"]["codes"] == sorted(
        {*INCIDENT_CODES, new_code}
    )
    assert second["unavailable_since"] == first["unavailable_since"]
    assert _outputs(outputs)["collection_required"] == "true"

    # Codes that no longer occur are dropped from the public reason.
    extra.clear()
    third = queue_run("third")
    assert third["unavailable_reasons"]["agent_health"]["codes"] == list(INCIDENT_CODES)
    assert _outputs(outputs)["collection_required"] == "false"

    # Once the last-known-good bytes pass, the surface is a plain fallback.
    accepted.add("old")
    recovered = queue_run("fourth")
    assert recovered["fallback_surfaces"] == ["agent_health"]
    assert "unavailable_surfaces" not in recovered
    assert recovered["final_degradations"] == []
    assert _outputs(outputs)["unavailable_surfaces"] == ""


def test_selector_stops_when_an_unavailable_check_is_skipped_instead_of_downgraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Narrowing the declaration re-raises the skipped error; publish the passing set."""
    repo, baseline, state_path, _ = _agent_health_contract_repo(
        tmp_path, monkeypatch, baseline_contract="current"
    )
    audit_runs: list[bool] = []

    class SkippedWhenUnavailableAudit(DashboardAudit):
        def audit_publication_surface_files(self) -> None:
            return None

        def run(self):
            audit_runs.append("agent_health" in self.unavailable_surfaces())
            if len(audit_runs) > 20:
                pytest.fail("publication selection did not converge")
            if not audit_runs[-1]:
                self.error(
                    "operations-stale-source",
                    "agent health is older than the snapshot",
                    "data/vllm/ci/operations_v2.json",
                    context={"source": "agent_health"},
                )
            self.accept_unavailable_surfaces()
            return self.report

    monkeypatch.setattr(selector_module, "DashboardAudit", SkippedWhenUnavailableAudit)
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"candidate"}\n')
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo, baseline, state_path, refresh_only_surface="queue"
    )

    assert audit_runs == [False, False, True, False, True]
    assert state["unavailable_surfaces"] == ["agent_health"]
    assert state["unavailable_reasons"]["agent_health"]["codes"] == ["operations-stale-source"]
    assert state["final_errors"] == []
    assert json.loads((repo / QUEUE_JOBS_RELATIVE).read_text()) == {"generation": "candidate"}


def test_never_publishable_finding_blocks_once_last_known_good_has_it_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unsafe = Finding(
        "error",
        "public-manifest-invalid",
        "the public data manifest cannot be read",
        "config/public_data_manifest.json",
    )
    repo, baseline, state_path, audit_runs = _agent_health_contract_repo(
        tmp_path,
        monkeypatch,
        baseline_contract="current",
        extra_findings=(unsafe,),
    )
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"candidate"}\n')
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    with pytest.raises(RuntimeError, match="still fails the complete dashboard audit"):
        selector_module.select_publication(repo, baseline, state_path)

    state = json.loads(state_path.read_text())
    assert state["mode"] == "blocked"
    assert state["fallback_surfaces"] == ["agent_health", "queue"]
    assert state["final_errors"][0]["code"] == "public-manifest-invalid"
    assert audit_runs == ["run", "run"]


def test_unknown_finding_serves_last_known_good_then_publishes_fresh_with_a_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finding no surface owns never refuses a run that has a validated baseline."""
    unknown = Finding(
        "error",
        "brand-new-audit-code",
        "an invariant nothing owns failed",
        "data/vllm/ci/operations_v2.json",
    )
    repo, baseline, state_path, _ = _agent_health_contract_repo(
        tmp_path,
        monkeypatch,
        baseline_contract="current",
        extra_findings=(unknown,),
    )
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"candidate"}\n')
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))

    first = selector_module.select_publication(repo, baseline, state_path)

    assert first["mode"] == "fallback"
    assert first["fallback_surfaces"] == ["agent_health", "queue"]
    assert "unavailable_surfaces" not in first
    assert first["final_errors"] == []
    assert first["final_degradations"][0]["code"] == "brand-new-audit-code"
    assert first["final_degradations"][0]["context"]["tolerated"] is True
    assert json.loads((repo / QUEUE_JOBS_RELATIVE).read_text()) == {"generation": "baseline"}
    assert _outputs(outputs)["blocked"] == "false"
    assert _outputs(outputs)["alertable_degradation"] == "true"

    # Restoring data did not repair it, so the next run keeps the fresh data.
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "published last-known-good")
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"next"}\n')

    second = selector_module.select_publication(
        repo, _git(repo, "rev-parse", "HEAD"), state_path
    )

    assert second["mode"] == "degraded"
    assert second["fallback_surfaces"] == []
    assert second["fresh_degraded_surfaces"] == ["agent_health", "queue"]
    assert second["final_degradations"][0]["context"]["tolerated"] is True
    assert json.loads((repo / QUEUE_JOBS_RELATIVE).read_text()) == {"generation": "next"}


def test_audit_check_exception_falls_back_only_its_surface(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check that crashes on last-known-good data too never blanks its surface."""
    repo, baseline, state_path, _ = _agent_health_contract_repo(
        tmp_path, monkeypatch, baseline_contract="current"
    )

    class CrashingAudit(DashboardAudit):
        def audit_publication_surface_files(self) -> None:
            return None

        def audit_agent_health_contract(self) -> None:
            payload = json.loads((self.root / AGENT_HEALTH_RELATIVE).read_text())
            payload["rows"]["unexpected"]

    monkeypatch.setattr(
        audit_module,
        "DATA_CHECKS",
        (("audit_agent_health_contract", ("agent_health",)),),
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", CrashingAudit)
    (repo / AGENT_HEALTH_RELATIVE).write_text('{"contract":"current","rows":null}\n')
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"candidate"}\n')
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(repo, baseline, state_path)

    assert state["fallback_surfaces"] == ["agent_health"]
    assert "unavailable_surfaces" not in state
    assert state["candidate_errors"][0]["context"]["check"] == "audit_agent_health_contract"
    assert state["final_errors"] == []
    [crash] = state["final_degradations"]
    assert (crash["code"], crash["surfaces"]) == ("audit-check-crashed", ["agent_health"])
    assert crash["context"]["tolerated"] is True
    assert json.loads((repo / AGENT_HEALTH_RELATIVE).read_text()) == {"contract": "current"}
    assert json.loads((repo / QUEUE_JOBS_RELATIVE).read_text()) == {"generation": "candidate"}

    # Falling back did not repair it, so the next run keeps the fresh data.
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "published last-known-good")
    (repo / AGENT_HEALTH_RELATIVE).write_text('{"contract":"current","rows":null}\n')

    second = selector_module.select_publication(
        repo, _git(repo, "rev-parse", "HEAD"), state_path
    )

    assert second["fallback_surfaces"] == []
    assert second["fresh_degraded_surfaces"] == ["agent_health"]
    assert second["final_degradations"][0]["context"]["tolerated"] is True


def test_live_contract_failure_falls_back_its_surface_and_publishes_the_rest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, baseline, state_path, _ = _agent_health_contract_repo(
        tmp_path, monkeypatch, baseline_contract="current"
    )
    (repo / AGENT_HEALTH_RELATIVE).write_text('{"contract":"current","rows":"candidate"}\n')
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"candidate"}\n')
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    def live_contracts() -> list[Finding]:
        if "candidate" not in (repo / AGENT_HEALTH_RELATIVE).read_text():
            return []
        return [Finding(
            "error",
            surfaces_module.LIVE_CONTRACT_FINDING_CODE,
            "live snapshot contract failed: test_agent_health_rows",
            context={"nodeid": "test_agent_health_rows", "surfaces": ["agent_health"]},
        )]

    state = selector_module.select_publication(
        repo, baseline, state_path, live_contracts=live_contracts
    )

    assert state["mode"] == "fallback"
    assert state["fallback_surfaces"] == ["agent_health"]
    assert "unavailable_surfaces" not in state
    assert state["candidate_errors"][0]["code"] == "live-data-contract-failure"
    assert json.loads((repo / AGENT_HEALTH_RELATIVE).read_text()) == {"contract": "current"}
    assert json.loads((repo / QUEUE_JOBS_RELATIVE).read_text()) == {"generation": "candidate"}


def _live_contract_failure(*surfaces: str) -> Finding:
    return Finding(
        "error",
        surfaces_module.LIVE_CONTRACT_FINDING_CODE,
        "live snapshot contract failed: test_contract",
        context={"nodeid": "test_contract", "surfaces": list(surfaces)},
    )


def test_live_contract_failing_on_last_known_good_too_keeps_the_surface_published(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A contract no data satisfies is a test defect, not a reason to blank."""
    repo, baseline, state_path, _ = _agent_health_contract_repo(
        tmp_path, monkeypatch, baseline_contract="current"
    )
    (repo / AGENT_HEALTH_RELATIVE).write_text('{"contract":"current","rows":1}\n')
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"candidate"}\n')
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        state_path,
        live_contracts=lambda: [_live_contract_failure("agent_health")],
    )

    assert state["mode"] == "fallback"
    assert state["fallback_surfaces"] == ["agent_health"]
    assert "unavailable_surfaces" not in state
    assert state["final_errors"] == []
    [record] = state["final_degradations"]
    assert (record["code"], record["surfaces"]) == (
        "live-data-contract-failure", ["agent_health"]
    )
    assert json.loads((repo / AGENT_HEALTH_RELATIVE).read_text()) == {"contract": "current"}
    assert json.loads((repo / QUEUE_JOBS_RELATIVE).read_text()) == {"generation": "candidate"}


def test_ownerless_finding_on_fresh_data_only_does_not_hold_back_the_next_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Last-known-good clears it, yet the next run must not fall back again."""
    repo, baseline, state_path, _ = _agent_health_contract_repo(
        tmp_path, monkeypatch, baseline_contract="current"
    )
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    def live_contracts() -> list[Finding]:
        if "baseline" in (repo / QUEUE_JOBS_RELATIVE).read_text():
            return []
        return [_live_contract_failure()]

    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"candidate"}\n')
    first = selector_module.select_publication(
        repo, baseline, state_path, live_contracts=live_contracts
    )

    assert first["fallback_surfaces"] == ["agent_health", "queue"]
    assert "unavailable_surfaces" not in first
    assert first["final_degradations"][0]["context"]["tolerated"] is True

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "published last-known-good")
    (repo / QUEUE_JOBS_RELATIVE).write_text('{"generation":"next"}\n')
    second = selector_module.select_publication(
        repo, _git(repo, "rev-parse", "HEAD"), state_path, live_contracts=live_contracts
    )

    assert second["mode"] == "degraded"
    assert second["fallback_surfaces"] == []
    assert second["fresh_degraded_surfaces"] == ["agent_health", "queue"]
    assert json.loads((repo / QUEUE_JOBS_RELATIVE).read_text()) == {"generation": "next"}


def test_byte_budget_failure_never_publishes_a_surface_as_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    budget_error = Finding(
        "error",
        "public-file-budget",
        "agent health exceeds its public byte budget",
        AGENT_HEALTH_RELATIVE,
    )
    repo, baseline, state_path, _ = _agent_health_contract_repo(
        tmp_path,
        monkeypatch,
        baseline_contract="current",
        extra_findings=(budget_error,),
    )
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    with pytest.raises(RuntimeError, match="last-known-good surface selection still fails"):
        selector_module.select_publication(repo, baseline, state_path)

    state = json.loads(state_path.read_text())
    assert state["mode"] == "blocked"
    assert state["fallback_surfaces"] == ["agent_health"]
    assert "unavailable_surfaces" not in state


def test_last_known_good_is_preferred_when_it_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, baseline, state_path, _ = _agent_health_contract_repo(
        tmp_path, monkeypatch, baseline_contract="current"
    )
    (repo / AGENT_HEALTH_RELATIVE).write_text('{"contract":"old"}\n')
    outputs = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(outputs))

    state = selector_module.select_publication(repo, baseline, state_path)

    assert state["mode"] == "fallback"
    assert state["fallback_surfaces"] == ["agent_health"]
    assert "unavailable_surfaces" not in state
    assert json.loads((repo / AGENT_HEALTH_RELATIVE).read_text()) == {"contract": "current"}
    assert _outputs(outputs)["unavailable_surfaces"] == ""
    assert _outputs(outputs)["collection_required"] == "false"


def test_active_retry_reconciliation_is_debounced_after_coherent_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    health_relative = "data/vllm/ci/ci_health.json"
    analytics_relative = "data/vllm/ci/analytics.json"
    health_path = repo / health_relative
    analytics_path = repo / analytics_relative
    health_path.parent.mkdir(parents=True)

    def health_payload(
        signal_build: int,
        *,
        active_retry: bool,
    ) -> dict:
        return {
            "upstream": {
                "latest_build": {"build_number": signal_build},
                "latest_test_signal_build": {"build_number": signal_build},
                "latest_pipeline_build": {
                    "build_number": 101,
                    "active_retry": active_retry,
                },
            }
        }

    health_path.write_text(json.dumps(health_payload(101, active_retry=False)))
    analytics_path.write_text(json.dumps({"build": 101}))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated completed retry build")
    baseline = _git(repo, "rev-parse", "HEAD")

    health_path.write_text(json.dumps(health_payload(100, active_retry=True)))
    analytics_path.write_text(json.dumps({"build": 100}))
    specs = {
        "ci_core": SurfaceSpec(required_paths=(health_relative,)),
        "ci_analytics": SurfaceSpec(required_paths=(analytics_relative,)),
    }
    audited_generations = []
    preflight_analytics_builds = []
    preflight_audits = []

    class ActiveRetryAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(
                errors=[],
                degradations=[],
                findings=[],
            )

        def audit_publication_surface_files(self) -> None:
            return None

        def audit_ci_health(self) -> None:
            preflight_audits.append("audit_ci_health")

        def audit_root_test_results(self) -> None:
            preflight_audits.append("audit_root_test_results")

        def audit_shard_bases(self) -> None:
            preflight_audits.append("audit_shard_bases")

        def audit_analytics(self) -> None:
            preflight_audits.append("audit_analytics")
            preflight_analytics_builds.append(
                json.loads(analytics_path.read_text())["build"]
            )

        def audit_amd_matrix(self) -> None:
            preflight_audits.append("audit_amd_matrix")

        def run(self) -> SimpleNamespace:
            audited_generations.append((
                json.loads(health_path.read_text())["upstream"][
                    "latest_test_signal_build"
                ]["build_number"],
                json.loads(analytics_path.read_text())["build"],
            ))
            return SimpleNamespace(errors=[], degradations=[])

    monkeypatch.setattr(selector_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(audit_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(surfaces_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", ActiveRetryAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    output = tmp_path / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    state_path = repo / "data/vllm/ci/publication_state.json"

    state = selector_module.select_publication(
        repo,
        baseline,
        state_path,
    )

    assert state["fallback_surfaces"] == ["ci_analytics", "ci_core"]
    assert json.loads(health_path.read_text()) == health_payload(
        101,
        active_retry=False,
    )
    assert json.loads(analytics_path.read_text()) == {"build": 101}
    assert state["incident_policy"]["alert"] is False
    assert state["incident_policy"]["reason"] == (
        "active-upstream-retry-first-observation"
    )
    assert audited_generations == [(101, 101), (101, 101)]
    assert preflight_analytics_builds == [100]
    assert preflight_audits == list(
        selector_module.UPSTREAM_RETRY_CANDIDATE_AUDITS
    )
    assert {
        finding["code"] for finding in state["candidate_errors"]
    } == {"publication-upstream-retry-provisional"}
    assert state["upstream_retry_observations"] == [{
        "kind": "published-build-active-retry",
        "surface": "ci_core",
        "pipeline": "upstream",
        "build_number": 101,
        "candidate_test_signal_build_number": 100,
        "persistence_runs": 1,
        "alertable": False,
    }]
    assert all(
        finding["context"]["alertable"] is False
        for finding in state["candidate_errors"]
    )
    assert "degraded=true" in output.read_text()
    assert "blocked=false" in output.read_text()
    assert "alertable_degradation=false" in output.read_text()
    assert "transient_alert_suppressed=true" in output.read_text()

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "publish first retry fallback")
    second_baseline = _git(repo, "rev-parse", "HEAD")
    health_path.write_text(json.dumps(health_payload(100, active_retry=True)))
    analytics_path.write_text(json.dumps({"build": 100}))
    audited_generations.clear()
    preflight_analytics_builds.clear()
    preflight_audits.clear()
    output.write_text("")

    second_state = selector_module.select_publication(
        repo,
        second_baseline,
        state_path,
    )

    assert audited_generations == [(101, 101), (101, 101)]
    assert preflight_analytics_builds == [100]
    assert preflight_audits == list(
        selector_module.UPSTREAM_RETRY_CANDIDATE_AUDITS
    )
    assert second_state["incident_policy"]["alert"] is True
    assert second_state["incident_policy"]["reason"] == (
        "active-upstream-retry-persisted"
    )
    assert second_state["upstream_retry_observations"][0][
        "persistence_runs"
    ] == 2
    assert "alertable_degradation=true" in output.read_text()
    assert "transient_alert_suppressed=false" in output.read_text()


@pytest.mark.parametrize(
    ("defect", "expected_code"),
    (
        ("summary", "matrix-summary"),
        ("analytics-build", "matrix-analytics-build"),
        ("health-build", "matrix-health-build"),
    ),
)
def test_active_retry_preflight_preserves_real_candidate_matrix_defects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
    expected_code: str,
) -> None:
    repo = tmp_path / "repo"
    health_relative = "data/vllm/ci/ci_health.json"
    analytics_relative = "data/vllm/ci/analytics.json"
    matrix_relative = "data/vllm/ci/amd_test_matrix.json"
    parity_relative = "data/vllm/ci/parity_report.json"
    paths = {
        relative: repo / relative
        for relative in (
            health_relative,
            analytics_relative,
            matrix_relative,
            parity_relative,
        )
    }
    paths[health_relative].parent.mkdir(parents=True)

    def health_payload(signal_build: int, *, active_retry: bool) -> dict:
        return {
            "amd": {
                "latest_build": {
                    "build_number": signal_build,
                    "by_hardware": {"mi300": {"groups": 1}},
                },
                "latest_test_signal_build": {"build_number": signal_build},
                "latest_pipeline_build": {
                    "build_number": 101,
                    "active_retry": active_retry,
                },
            }
        }

    def analytics_payload(build: int) -> dict:
        return {"ci": {"builds": [{"number": build, "jobs": [{"name": "AMD test", "agent_queue": "amd-mi300"}]}]}}

    def matrix_payload(build: int, *, corrupt_summary: bool = False) -> dict:
        summary = {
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
        }
        if corrupt_summary:
            summary["unique_groups"] = 999
        return {
            "source": {"latest_build_number": build},
            "architectures": [{
                "id": "mi300",
                "group_count": 1,
                "nightly_match_count": 1,
            }],
            "rows": [{
                "id": "matrix-row",
                "title": "matrix row",
                "coverage_count": 1,
                "nightly_coverage_count": 1,
                "cells": {
                    "mi300": {
                        "exists": True,
                        "latest_matched": True,
                        "latest_state": "passed",
                        "raw_variant_count": 1,
                    }
                },
            }],
            "summary": summary,
        }

    baseline_health = health_payload(101, active_retry=False)
    baseline_analytics = analytics_payload(101)
    baseline_matrix = matrix_payload(101)
    parity = {
        "job_groups": [{
            "amd_hardware": ["mi300"],
            "amd_hw_failures": {},
            "amd_hw_canceled": {},
        }]
    }
    paths[health_relative].write_text(json.dumps(baseline_health))
    paths[analytics_relative].write_text(json.dumps(baseline_analytics))
    paths[matrix_relative].write_text(json.dumps(baseline_matrix))
    paths[parity_relative].write_text(json.dumps(parity))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated completed AMD build")
    baseline = _git(repo, "rev-parse", "HEAD")

    candidate_analytics_build = 99 if defect in {
        "analytics-build",
        "health-build",
    } else 100
    candidate_matrix_build = 99 if defect == "health-build" else 100
    paths[health_relative].write_text(
        json.dumps(health_payload(100, active_retry=True))
    )
    paths[analytics_relative].write_text(
        json.dumps(analytics_payload(candidate_analytics_build))
    )
    paths[matrix_relative].write_text(json.dumps(matrix_payload(
        candidate_matrix_build,
        corrupt_summary=defect == "summary",
    )))

    specs = {
        "ci_core": SurfaceSpec(required_paths=(
            health_relative,
            matrix_relative,
            parity_relative,
        )),
        "ci_analytics": SurfaceSpec(required_paths=(analytics_relative,)),
    }

    class RealMatrixPreflightAudit(DashboardAudit):
        def audit_publication_surface_files(self) -> None:
            return None

        def audit_ci_health(self) -> None:
            return None

        def audit_root_test_results(self) -> None:
            return None

        def audit_shard_bases(self) -> None:
            return None

        def audit_analytics(self) -> None:
            return None

        def run(self):
            return self.report

    monkeypatch.setattr(selector_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(audit_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(surfaces_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", RealMatrixPreflightAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    output = tmp_path / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "data/vllm/ci/publication_state.json",
    )

    defect_findings = [
        finding
        for finding in state["candidate_errors"]
        if finding["code"] == expected_code
    ]
    assert len(defect_findings) == 1
    assert defect_findings[0]["context"]["publication_phase"] == (
        selector_module.UPSTREAM_RETRY_CANDIDATE_PHASE
    )
    assert state["mode"] == "fallback"
    assert state["fallback_surfaces"] == ["ci_analytics", "ci_core"]
    assert state["incident_policy"]["alert"] is True
    assert json.loads(paths[health_relative].read_text()) == baseline_health
    assert json.loads(paths[analytics_relative].read_text()) == baseline_analytics
    assert json.loads(paths[matrix_relative].read_text()) == baseline_matrix
    assert "alertable_degradation=true" in output.read_text()


def test_active_retry_alert_requires_two_consecutive_observations() -> None:
    observation = {
        "kind": "published-build-active-retry",
        "surface": "ci_core",
        "pipeline": "amd",
        "build_number": 101,
        "candidate_test_signal_build_number": 100,
    }
    first, first_streaks = selector_module._upstream_retry_incident_policy(
        [observation], None
    )
    second, second_streaks = selector_module._upstream_retry_incident_policy(
        [observation], {"upstream_retry_streaks": first_streaks}
    )
    recovered, recovered_streaks = selector_module._upstream_retry_incident_policy(
        [], {"upstream_retry_streaks": second_streaks}
    )
    after_recovery, _ = selector_module._upstream_retry_incident_policy(
        [observation], {"upstream_retry_streaks": recovered_streaks}
    )

    assert first["alert"] is False
    assert first["max_observed_streak"] == 1
    assert second["alert"] is True
    assert second["max_observed_streak"] == 2
    assert recovered["alert"] is False
    assert recovered_streaks == {}
    assert after_recovery["alert"] is False


def test_active_retry_candidate_mismatch_is_not_treated_as_restore_skew() -> None:
    record = {
        "code": "analytics-jsonl-build-mismatch",
        "surfaces": ["ci_analytics", "ci_core"],
        "context": {
            "pipeline": "upstream",
            "publication_phase": selector_module.UPSTREAM_RETRY_CANDIDATE_PHASE,
        },
    }

    assert selector_module._retry_reconciliation_finding(
        record,
        {"upstream"},
    ) is False


def test_active_retry_does_not_suppress_an_unrelated_publication_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {
        "generated_at": "2026-09-01T12:34:56Z",
        "mode": "fallback",
        "degraded_surfaces": ["ci_core"],
        "fallback_surfaces": ["ci_core"],
        "collector_failures": [],
        "incident_policy": {
            "alert": True,
            "reason": "non-collector-publication-finding",
        },
        "candidate_errors": [{
            "severity": "error",
            "code": "matrix-summary-mismatch",
            "message": "matrix totals do not reconcile",
            "path": "data/vllm/ci/amd_test_matrix.json",
            "surfaces": ["ci_core"],
        }],
        "candidate_degradations": [],
        "final_errors": [],
        "final_degradations": [],
    }
    observation = {
        "kind": "published-build-active-retry",
        "surface": "ci_core",
        "pipeline": "amd",
        "build_number": 101,
        "candidate_test_signal_build_number": 100,
    }
    policy = {
        "alert": False,
        "reason": "active-upstream-retry-first-observation",
        "max_observed_streak": 1,
    }
    output = tmp_path / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    selector_module._apply_upstream_retry_reporting_policy(
        state,
        [observation],
        policy,
        forced=set(),
    )
    selector_module._emit_outputs(state)

    assert state["incident_policy"]["alert"] is True
    assert "context" not in state["candidate_errors"][0]
    assert "alertable_degradation=true" in output.read_text()
    assert "transient_alert_suppressed=false" in output.read_text()
    assert "generated_at=2026-09-01T12:34:56Z" in output.read_text()


def test_transient_collector_alert_requires_two_consecutive_fallbacks() -> None:
    failure = {
        "surface": "ci_analytics",
        "collector": "collect_analytics.py",
        "step": "Collect CI analytics",
        "reason_class": "rate-limit",
    }
    first, first_streaks = selector_module._collector_incident_policy(
        [failure], None, has_untyped_forced_surface=False
    )
    second, second_streaks = selector_module._collector_incident_policy(
        [failure], {"collector_failure_streaks": first_streaks},
        has_untyped_forced_surface=False,
    )
    recovered, recovered_streaks = selector_module._collector_incident_policy(
        [], {"collector_failure_streaks": second_streaks},
        has_untyped_forced_surface=False,
    )
    after_recovery, _ = selector_module._collector_incident_policy(
        [failure], {"collector_failure_streaks": recovered_streaks},
        has_untyped_forced_surface=False,
    )

    assert first["alert"] is False
    assert first["max_observed_streak"] == 1
    assert second["alert"] is True
    assert second["max_observed_streak"] == 2
    assert recovered_streaks == {}
    assert after_recovery["alert"] is False
    assert after_recovery["max_observed_streak"] == 1


def test_transient_collector_persistence_survives_reason_reclassification() -> None:
    first_failure = {
        "surface": "ci_analytics",
        "collector": "collect_analytics.py",
        "step": "Collect CI analytics",
        "reason_class": "timeout",
    }
    reclassified_failure = {
        **first_failure,
        "reason_class": "transient-http",
    }

    first, first_streaks = selector_module._collector_incident_policy(
        [first_failure], None, has_untyped_forced_surface=False
    )
    second, second_streaks = selector_module._collector_incident_policy(
        [reclassified_failure],
        {"collector_failure_streaks": first_streaks},
        has_untyped_forced_surface=False,
    )

    assert first["alert"] is False
    assert second["alert"] is True
    assert second["reason"] == "transient-collector-failure-persisted"
    assert second["max_observed_streak"] == 2
    assert len(first_streaks) == len(second_streaks) == 1


def test_legacy_ci_state_migrates_clocks_without_restoring_independent_domains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    original_since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, baseline_bytes = _write_legacy_ci_baseline(repo, original_since)
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "legacy monolithic fallback")
    baseline = _git(repo, "rev-parse", "HEAD")

    child_paths = {
        surface: surfaces_module.PRE_VIEW_RETIREMENT_SURFACE_SPECS[surface].required_paths[0]
        for surface in (
            "ci_core",
            "ci_analytics",
            "ci_gating",
            "ci_changes",
            "ci_hotness",
        )
    }
    for surface, relative in child_paths.items():
        (repo / relative).write_text(
            json.dumps({"selection": "candidate", "surface": surface}) + "\n"
        )

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[])

    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        state_path,
        forced_degraded=("ci_core",),
    )

    fallback = {"ci_core"}
    assert set(state["fallback_surfaces"]) == fallback
    assert "ci" not in state["degraded_surfaces"]
    assert state["degraded_since"] == {
        surface: original_since for surface in fallback
    }
    assert state["fallback_since"] == {
        surface: original_since for surface in fallback
    }
    assert set(state["restored_paths"]) == fallback
    assert set(state["restored_manifest"]) == fallback
    for surface in fallback:
        relative = child_paths[surface]
        assert (repo / relative).read_bytes() == baseline_bytes[relative]
    for surface in {"ci_analytics", "ci_gating", "ci_changes", "ci_hotness"}:
        relative = child_paths[surface]
        assert json.loads((repo / relative).read_text()) == {
            "selection": "candidate",
            "surface": surface,
        }


def test_legacy_ci_state_drops_independently_mutated_watcher_ledger(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, _ = _write_legacy_ci_baseline(repo, now)
    ledger_relative = CI_CORE_WATCHER_STATE_PATHS[0]
    ledger = repo / ledger_relative
    original = b'{"active":{"before":true}}\n'
    ledger.write_bytes(original)
    state = json.loads(state_path.read_text())
    state["restored_manifest"]["ci"][ledger_relative] = _manifest_descriptor(
        original
    )
    state["restored_paths"] = {
        "ci": sorted(state["restored_manifest"]["ci"]),
    }
    state_path.write_text(json.dumps(state))

    # Watcher hysteresis is deliberately allowed to advance independently of
    # publication data and therefore no longer participates in the proof.
    ledger.write_text('{"active":{"after":true}}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "legacy fallback with newer watcher state")
    baseline = _git(repo, "rev-parse", "HEAD")

    migrated = selector_module._baseline_publication_state(
        repo, baseline, state_path
    )

    assert migrated is not None
    assert set(migrated["fallback_surfaces"]) == {"ci_core", "ci_analytics"}
    assert all(
        ledger_relative not in entries
        for entries in migrated["restored_manifest"].values()
    )
    assert all(
        ledger_relative not in paths
        for paths in migrated["restored_paths"].values()
    )

    audit = DashboardAudit(repo, publication_state_path=state_path)
    assert audit.fallback_surfaces() == frozenset(migrated["fallback_surfaces"])
    assert "publication-fallback-manifest-mismatch" not in {
        finding.code for finding in audit.report.errors
    }


def test_pre_analytics_schema_v2_fallback_proof_and_clock_are_split(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, baseline_bytes = _write_legacy_ci_baseline(repo, since)
    old_specs = {
        "ci_core": PRE_ANALYTICS_CI_CORE_SURFACE_SPEC,
        "ci_gating": PRE_ANALYTICS_CI_GATING_SURFACE_SPEC,
    }
    manifests = {
        surface: {
            relative: _manifest_descriptor(baseline_bytes[relative])
            for relative in spec.required_paths
        }
        for surface, spec in old_specs.items()
    }
    state_path.write_text(json.dumps({
        "schema_version": 2,
        "generated_at": since,
        "baseline_ref": "0" * 40,
        "mode": "fallback",
        "degraded_surfaces": ["ci_core", "ci_gating"],
        "fresh_degraded_surfaces": [],
        "fallback_surfaces": ["ci_core", "ci_gating"],
        "degraded_since": {"ci_core": since, "ci_gating": since},
        "fallback_since": {"ci_core": since, "ci_gating": since},
        "fallback_max_age_hours": 36,
        "restored_paths": {
            surface: sorted(entries) for surface, entries in manifests.items()
        },
        "restored_manifest": manifests,
    }))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "pre-analytics schema-v2 fallback")
    baseline = _git(repo, "rev-parse", "HEAD")

    migrated = selector_module._baseline_publication_state(
        repo, baseline, state_path
    )

    assert migrated is not None
    expected = {"ci_core", "ci_analytics"}
    assert migrated["surface_contract_version"] == surfaces_module.SURFACE_CONTRACT_VERSION
    assert set(migrated["fallback_surfaces"]) == expected
    assert migrated["fallback_since"] == {
        surface: since for surface in expected
    }
    assert set(migrated["restored_manifest"]) == expected
    assert set(migrated["restored_manifest"]["ci_analytics"]) == {
        "data/vllm/ci/analytics.json"
    }
    assert "ci_gating" not in migrated["restored_manifest"]


def test_contract_v5_ci_core_fallback_is_not_reinterpreted_as_pre_analytics(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries: dict[str, dict[str, int | str]] = {}
    for relative in SURFACE_SPECS["ci_core"].required_paths:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps({"path": relative}) + "\n").encode()
        path.write_bytes(payload)
        entries[relative] = _manifest_descriptor(payload)
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.write_text(json.dumps({
        "schema_version": 2,
        "surface_contract_version": surfaces_module.SURFACE_CONTRACT_VERSION,
        "generated_at": since,
        "baseline_ref": "0" * 40,
        "mode": "fallback",
        "degraded_surfaces": ["ci_core"],
        "fresh_degraded_surfaces": [],
        "fallback_surfaces": ["ci_core"],
        "degraded_since": {"ci_core": since},
        "fallback_since": {"ci_core": since},
        "fallback_max_age_hours": 36,
        "restored_paths": {"ci_core": sorted(entries)},
        "restored_manifest": {"ci_core": entries},
    }))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "contract-v5 ci-core fallback")
    baseline = _git(repo, "rev-parse", "HEAD")

    validated = selector_module._baseline_publication_state(
        repo,
        baseline,
        state_path,
    )

    assert validated is not None
    assert validated["surface_contract_version"] == surfaces_module.SURFACE_CONTRACT_VERSION
    assert validated["degraded_surfaces"] == ["ci_core"]
    assert validated["fallback_surfaces"] == ["ci_core"]
    assert set(validated["restored_manifest"]) == {"ci_core"}


def test_unknown_surface_contract_is_not_reinterpreted_as_pre_analytics(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps({
        "schema_version": 2,
        "surface_contract_version": 999,
        "generated_at": since,
        "baseline_ref": "0" * 40,
        "mode": "degraded",
        "degraded_surfaces": ["ci_core"],
        "fresh_degraded_surfaces": ["ci_core"],
        "fallback_surfaces": [],
        "degraded_since": {"ci_core": since},
        "fallback_since": {},
        "fallback_max_age_hours": 36,
        "restored_paths": {},
        "restored_manifest": {},
    }))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "unknown surface contract")
    baseline = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RuntimeError, match="unsupported surface contract"):
        selector_module._baseline_publication_state(
            repo,
            baseline,
            state_path,
        )


@pytest.mark.parametrize("invalid_contract", [5.0, True, "5"])
def test_non_integer_surface_contract_is_rejected(
    tmp_path: Path,
    invalid_contract: object,
) -> None:
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps({
        "schema_version": 2,
        "surface_contract_version": invalid_contract,
        "generated_at": since,
        "baseline_ref": "0" * 40,
        "mode": "current",
        "degraded_surfaces": [],
        "fresh_degraded_surfaces": [],
        "fallback_surfaces": [],
        "degraded_since": {},
        "fallback_since": {},
        "fallback_max_age_hours": 36,
        "restored_paths": {},
        "restored_manifest": {},
    }))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "invalid surface contract")
    baseline = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RuntimeError, match="invalid surface contract"):
        selector_module._baseline_publication_state(repo, baseline, state_path)


def test_v4_queue_fallback_is_partitioned_before_live_only_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, baseline_bytes = _write_v4_queue_fallback_baseline(repo, since)
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "contract-v4 queue fallback")
    baseline = _git(repo, "rev-parse", "HEAD")

    candidate_live: dict[str, bytes] = {}
    for relative in SURFACE_SPECS["queue"].required_paths:
        payload = (
            json.dumps({"selection": "live-candidate", "path": relative}) + "\n"
        ).encode()
        (repo / relative).write_bytes(payload)
        candidate_live[relative] = payload

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[], degradations=[])

    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        state_path,
        refresh_only_surface="queue",
    )

    companions = {"queue_capacity", "queue_omni", "queue_workload"}
    assert state["surface_contract_version"] == surfaces_module.SURFACE_CONTRACT_VERSION
    assert set(state["degraded_surfaces"]) == companions
    assert state["fresh_degraded_surfaces"] == []
    assert set(state["fallback_surfaces"]) == companions
    assert state["degraded_since"] == {
        surface: since for surface in companions
    }
    assert state["fallback_since"] == {
        surface: since for surface in companions
    }
    assert set(state["restored_manifest"]) == companions
    assert set(state["restored_paths"]) == companions
    assert "queue" not in state["restored_manifest"]

    for relative, payload in candidate_live.items():
        assert (repo / relative).read_bytes() == payload
    for surface in companions:
        expected = {
            relative
            for relative in baseline_bytes
            if relative in {
                *SURFACE_SPECS[surface].required_paths,
                *SURFACE_SPECS[surface].optional_paths,
            }
        }
        assert set(state["restored_manifest"][surface]) == expected
        assert set(state["restored_paths"][surface]) == expected
        for relative in expected:
            assert (repo / relative).read_bytes() == baseline_bytes[relative]


def test_v5_stale_companions_cannot_roll_back_live_queue_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, baseline_bytes = _write_v4_queue_fallback_baseline(repo, since)
    state_path.write_text(json.dumps({
        "schema_version": 2,
        "surface_contract_version": surfaces_module.SURFACE_CONTRACT_VERSION,
        "generated_at": since,
        "baseline_ref": "0" * 40,
        "mode": "current",
        "degraded_surfaces": [],
        "fresh_degraded_surfaces": [],
        "fallback_surfaces": [],
        "degraded_since": {},
        "fallback_since": {},
        "fallback_max_age_hours": 36,
        "restored_paths": {},
        "restored_manifest": {},
    }))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "contract-v5 current queue surfaces")
    baseline = _git(repo, "rev-parse", "HEAD")

    candidate_live: dict[str, bytes] = {}
    for relative in SURFACE_SPECS["queue"].required_paths:
        payload = (
            json.dumps({"selection": "live-candidate", "path": relative}) + "\n"
        ).encode()
        (repo / relative).write_bytes(payload)
        candidate_live[relative] = payload

    stale_findings = [
        Finding(
            "error",
            "operations-stale-source",
            f"{source} is stale",
            "data/vllm/ci/operations_v2.json",
            {"source": source},
        )
        for source in (
            "capacity_monitor",
            "omni_heuristic",
            "workload_mapping",
        )
    ]

    class CompanionStaleAudit:
        def __init__(self, *args, **kwargs):
            self.allow_fallback = kwargs.get("allow_publication_fallback") is True
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(
                errors=[] if self.allow_fallback else stale_findings,
                degradations=[],
            )

    monkeypatch.setattr(selector_module, "DashboardAudit", CompanionStaleAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        state_path,
        refresh_only_surface="queue",
    )

    companions = {"queue_capacity", "queue_omni", "queue_workload"}
    assert set(state["fallback_surfaces"]) == companions
    assert "queue" not in state["degraded_surfaces"]
    assert set(state["restored_manifest"]) == companions
    for relative, payload in candidate_live.items():
        assert (repo / relative).read_bytes() == payload
    for surface in companions:
        for relative in (
            *SURFACE_SPECS[surface].required_paths,
            *SURFACE_SPECS[surface].optional_paths,
        ):
            assert (repo / relative).read_bytes() == baseline_bytes[relative]


def test_v4_queue_fallback_migration_rejects_unverified_monolith(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, _ = _write_v4_queue_fallback_baseline(repo, since)
    state = json.loads(state_path.read_text())
    state["restored_manifest"]["queue"][
        "data/vllm/ci/workload_mapping.json"
    ]["sha256"] = "0" * 64
    state_path.write_text(json.dumps(state))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "tampered contract-v4 queue fallback")
    baseline = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RuntimeError, match="does not match its manifest"):
        selector_module._baseline_publication_state(
            repo,
            baseline,
            state_path,
        )


def test_v4_queue_fallback_migration_rejects_missing_manifest_path(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, _ = _write_v4_queue_fallback_baseline(repo, since)
    missing = "data/vllm/ci/workload_mapping.json"
    state = json.loads(state_path.read_text())
    del state["restored_manifest"]["queue"][missing]
    state["restored_paths"]["queue"].remove(missing)
    state_path.write_text(json.dumps(state))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "incomplete contract-v4 queue fallback")
    baseline = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RuntimeError, match="manifest path set.*inconsistent"):
        selector_module._baseline_publication_state(
            repo,
            baseline,
            state_path,
        )


def test_v4_fresh_degraded_queue_expands_clocks_without_restore_proof(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, _ = _write_v4_queue_fallback_baseline(repo, since)
    state = json.loads(state_path.read_text())
    state.update({
        "mode": "degraded",
        "degraded_surfaces": ["queue"],
        "fresh_degraded_surfaces": ["queue"],
        "fallback_surfaces": [],
        "degraded_since": {"queue": since},
        "fallback_since": {},
        "restored_paths": {},
        "restored_manifest": {},
    })
    state_path.write_text(json.dumps(state))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fresh-degraded contract-v4 queue")
    baseline = _git(repo, "rev-parse", "HEAD")

    migrated = selector_module._baseline_publication_state(
        repo,
        baseline,
        state_path,
    )

    assert migrated is not None
    assert migrated["surface_contract_version"] == surfaces_module.SURFACE_CONTRACT_VERSION
    assert migrated["mode"] == "degraded"
    assert set(migrated["degraded_surfaces"]) == selector_module.QUEUE_SPLIT_SURFACES
    assert set(migrated["fresh_degraded_surfaces"]) == (
        selector_module.QUEUE_SPLIT_SURFACES
    )
    assert migrated["fallback_surfaces"] == []
    assert migrated["degraded_since"] == {
        surface: since for surface in selector_module.QUEUE_SPLIT_SURFACES
    }
    assert migrated["fallback_since"] == {}
    assert migrated["restored_paths"] == {}
    assert migrated["restored_manifest"] == {}


def test_v4_mixed_queue_fallback_preserves_independent_non_queue_clock(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    queue_since = "2026-08-31T01:02:03Z"
    dns_since = "2026-08-31T04:05:06Z"
    state_path, _ = _write_v4_queue_fallback_baseline(repo, queue_since)
    state = json.loads(state_path.read_text())
    state.update({
        "mode": "mixed",
        "degraded_surfaces": ["dns_health", "queue"],
        "fresh_degraded_surfaces": ["dns_health"],
        "fallback_surfaces": ["queue"],
        "degraded_since": {
            "dns_health": dns_since,
            "queue": queue_since,
        },
        "fallback_since": {"queue": queue_since},
    })
    state_path.write_text(json.dumps(state))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "mixed contract-v4 queue fallback")
    baseline = _git(repo, "rev-parse", "HEAD")

    migrated = selector_module._baseline_publication_state(
        repo,
        baseline,
        state_path,
    )

    assert migrated is not None
    companions = selector_module.QUEUE_SPLIT_SURFACES
    assert migrated["surface_contract_version"] == surfaces_module.SURFACE_CONTRACT_VERSION
    assert migrated["mode"] == "mixed"
    assert migrated["fresh_degraded_surfaces"] == ["dns_health"]
    assert set(migrated["fallback_surfaces"]) == companions
    assert set(migrated["degraded_surfaces"]) == {"dns_health", *companions}
    assert migrated["degraded_since"] == {
        "dns_health": dns_since,
        **{surface: queue_since for surface in companions},
    }
    assert migrated["fallback_since"] == {
        surface: queue_since for surface in companions
    }
    assert set(migrated["restored_paths"]) == companions
    assert set(migrated["restored_manifest"]) == companions


def test_schema_v2_state_drops_independently_mutated_watcher_ledger(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, source_relative, ledger_relative = _write_v2_agent_health_baseline(
        repo, now
    )
    (repo / ledger_relative).write_text('{"active":{"after":true}}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v2 fallback with newer watcher state")
    baseline = _git(repo, "rev-parse", "HEAD")

    migrated = selector_module._baseline_publication_state(
        repo, baseline, state_path
    )

    assert migrated is not None
    assert migrated["fallback_surfaces"] == ["agent_health"]
    assert migrated["restored_paths"] == {"agent_health": [source_relative]}
    assert set(migrated["restored_manifest"]["agent_health"]) == {
        source_relative
    }

    audit = DashboardAudit(repo, publication_state_path=state_path)
    assert audit.fallback_surfaces() == frozenset({"agent_health"})
    assert "publication-fallback-manifest-mismatch" not in {
        finding.code for finding in audit.report.errors
    }


def test_schema_v2_state_still_rejects_non_ledger_manifest_tampering(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, source_relative, _ = _write_v2_agent_health_baseline(repo, now)
    (repo / source_relative).write_text('{"selection":"tampered"}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "tampered v2 fallback")
    baseline = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RuntimeError, match="does not match its manifest"):
        selector_module._baseline_publication_state(repo, baseline, state_path)

    audit = DashboardAudit(repo, publication_state_path=state_path)
    assert audit.fallback_surfaces() == frozenset()
    mismatches = [
        finding
        for finding in audit.report.errors
        if finding.code == "publication-fallback-manifest-mismatch"
    ]
    assert any(
        finding.context.get("path") == source_relative
        for finding in mismatches
    )


def test_schema_v2_state_still_rejects_non_ledger_restored_path_tampering(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path, source_relative, ledger_relative = (
        _write_v2_agent_health_baseline(repo, now)
    )
    state = json.loads(state_path.read_text())
    state["restored_paths"]["agent_health"] = [ledger_relative]
    state_path.write_text(json.dumps(state))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "tampered v2 restored path proof")
    baseline = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RuntimeError, match="restored paths .* inconsistent"):
        selector_module._baseline_publication_state(repo, baseline, state_path)

    audit = DashboardAudit(repo, publication_state_path=state_path)
    assert audit.fallback_surfaces() == frozenset()
    mismatches = [
        finding
        for finding in audit.report.errors
        if finding.code == "publication-fallback-manifest-mismatch"
    ]
    assert any(
        finding.context.get("surface") == "agent_health"
        and "restored path list" in finding.message
        for finding in mismatches
    )
    assert source_relative not in state["restored_paths"]["agent_health"]


def test_schema_v2_baseline_rejects_legacy_ci_alias(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.parent.mkdir(parents=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path.write_text(
        json.dumps(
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
            }
        )
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "invalid v2 legacy alias")
    baseline = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RuntimeError, match="publication state is inconsistent"):
        selector_module._baseline_publication_state(repo, baseline, state_path)


def test_clean_candidate_writes_schema_v2_current_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    source = repo / "data/source.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"version":"baseline"}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text('{"version":"candidate"}\n')

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            # Deliberately omit ``degradations`` to cover compatibility with
            # lightweight test fakes and older report implementations.
            return SimpleNamespace(errors=[])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/source.json",))},
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "publication-state.json",
    )

    assert source.read_text() == '{"version":"candidate"}\n'
    assert state == {
        "schema_version": 2,
        "surface_contract_version": surfaces_module.SURFACE_CONTRACT_VERSION,
        "generated_at": state["generated_at"],
        "baseline_ref": baseline,
        "mode": "current",
        "degraded_surfaces": [],
        "fresh_degraded_surfaces": [],
        "fallback_surfaces": [],
        "degraded_since": {},
        "fallback_since": {},
        "fallback_max_age_hours": 36,
        "collector_failures": [],
        "collector_failure_streaks": {},
        "collector_incident_policy": {
            "alert": True,
            "reason": "non-collector-publication-finding",
            "transient_persistence_runs_required": 2,
            "max_observed_streak": 0,
        },
        "incident_policy": {
            "alert": True,
            "reason": "non-collector-publication-finding",
            "transient_persistence_runs_required": 2,
            "max_observed_streak": 0,
        },
        "upstream_retry_observations": [],
        "upstream_retry_streaks": {},
        "candidate_errors": [],
        "candidate_degradations": [],
        "final_errors": [],
        "final_degradations": [],
        "restored_paths": {},
        "restored_manifest": {},
    }


@pytest.mark.parametrize("stale", [False, True], ids=("fresh", "stale"))
def test_dns_partial_warning_stays_local_unless_the_payload_is_stale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stale: bool,
) -> None:
    repo = tmp_path / "repo"
    source = repo / "data/vllm/ci/dns_failures.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"coverage":{"status":"partial"}}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated DNS baseline")
    baseline = _git(repo, "rev-parse", "HEAD")

    partial_warning = Finding(
        "warning",
        "dns-health-partial",
        "DNS health coverage is partial",
        "data/vllm/ci/dns_failures.json",
    )
    stale_degradation = Finding(
        "degradation",
        "dns-health-stale",
        "DNS health source is stale",
        "data/vllm/ci/dns_failures.json",
    )

    class DnsAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[], warnings=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(
                errors=[],
                degradations=[stale_degradation] if stale else [],
                warnings=[partial_warning],
            )

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {
            "dns_health": SurfaceSpec(
                required_paths=("data/vllm/ci/dns_failures.json",)
            )
        },
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", DnsAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "publication-state.json",
    )

    assert state["mode"] == ("degraded" if stale else "current")
    expected_surfaces = ["dns_health"] if stale else []
    assert state["degraded_surfaces"] == expected_surfaces
    assert state["fresh_degraded_surfaces"] == expected_surfaces
    assert state["fallback_surfaces"] == []
    assert state["candidate_degradations"] == (
        [
            {
                "severity": "degradation",
                "code": "dns-health-stale",
                "message": "DNS health source is stale",
                "path": "data/vllm/ci/dns_failures.json",
                "surfaces": ["dns_health"],
            }
        ]
        if stale
        else []
    )


def test_degradation_publishes_candidate_bytes_without_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    source = repo / "data/source.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"version":"baseline"}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text('{"version":"candidate"}\n')

    degradation = Finding(
        "degradation",
        "candidate-provisional",
        "candidate is usable but provisional",
        "data/source.json",
    )

    class DegradedAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[], degradations=[degradation])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/source.json",))},
    )
    monkeypatch.setattr(
        selector_module,
        "finding_owners",
        lambda finding: frozenset({"ci"}),
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", DegradedAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "publication-state.json",
    )

    assert source.read_text() == '{"version":"candidate"}\n'
    assert state["mode"] == "degraded"
    assert state["degraded_surfaces"] == ["ci"]
    assert state["fresh_degraded_surfaces"] == ["ci"]
    assert state["fallback_surfaces"] == []
    assert set(state["degraded_since"]) == {"ci"}
    assert state["fallback_since"] == {}
    assert state["restored_paths"] == {}
    assert state["restored_manifest"] == {}
    assert state["candidate_degradations"][0]["code"] == "candidate-provisional"


def test_long_lived_fresh_degradation_keeps_incident_age_without_expiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    source = repo / "data/source.json"
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.parent.mkdir(parents=True)
    source.write_text('{"version":"baseline"}\n')
    original_since = "2000-01-01T00:00:00Z"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "generated_at": original_since,
                "baseline_ref": "0" * 40,
                "mode": "degraded",
                "degraded_surfaces": ["ci"],
                "fresh_degraded_surfaces": ["ci"],
                "fallback_surfaces": [],
                "degraded_since": {"ci": original_since},
                "fallback_since": {},
                "fallback_max_age_hours": 36,
                "restored_paths": {},
                "restored_manifest": {},
            }
        )
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "degraded validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text('{"version":"candidate"}\n')

    degradation = Finding(
        "degradation",
        "candidate-provisional",
        "candidate is usable but provisional",
        "data/source.json",
    )

    class DegradedAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[], degradations=[degradation])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/source.json",))},
    )
    monkeypatch.setattr(
        selector_module,
        "finding_owners",
        lambda finding: frozenset({"ci"}),
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", DegradedAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(repo, baseline, state_path)

    assert source.read_text() == '{"version":"candidate"}\n'
    assert state["mode"] == "degraded"
    assert state["degraded_since"] == {"ci": original_since}
    assert state["fallback_since"] == {}
    assert state["restored_paths"] == {}
    assert state["restored_manifest"] == {}


def test_mixed_state_restores_only_hard_error_surface(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    ci_source = repo / "data/ci.json"
    queue_source = repo / "data/queue.json"
    ci_source.parent.mkdir(parents=True)
    ci_source.write_text('{"version":"ci-baseline"}\n')
    queue_source.write_text('{"version":"queue-baseline"}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    ci_source.write_text('{"version":"ci-candidate"}\n')
    queue_source.write_text('{"version":"queue-candidate"}\n')

    candidate_reports = iter([
        SimpleNamespace(
            errors=[Finding("error", "queue-invalid", "bad queue", "data/queue.json")],
            degradations=[
                Finding(
                    "degradation",
                    "ci-provisional",
                    "provisional CI",
                    "data/ci.json",
                )
            ],
        ),
        SimpleNamespace(errors=[], degradations=[]),
    ])

    class MixedAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return next(candidate_reports)

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {
            "ci": SurfaceSpec(required_paths=("data/ci.json",)),
            "queue": SurfaceSpec(required_paths=("data/queue.json",)),
        },
    )
    monkeypatch.setattr(
        selector_module,
        "finding_owners",
        lambda finding: frozenset(
            {"queue" if finding.path == "data/queue.json" else "ci"}
        ),
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", MixedAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "publication-state.json",
    )

    assert ci_source.read_text() == '{"version":"ci-candidate"}\n'
    assert queue_source.read_text() == '{"version":"queue-baseline"}\n'
    assert state["mode"] == "mixed"
    assert state["degraded_surfaces"] == ["ci", "queue"]
    assert state["fresh_degraded_surfaces"] == ["ci"]
    assert state["fallback_surfaces"] == ["queue"]
    assert set(state["degraded_since"]) == {"ci", "queue"}
    assert set(state["fallback_since"]) == {"queue"}
    assert set(state["restored_paths"]) == {"queue"}
    assert set(state["restored_manifest"]) == {"queue"}


def test_hard_error_wins_when_surface_is_also_degraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    source = repo / "data/source.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"version":"baseline"}\n')
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text('{"version":"candidate"}\n')

    reports = iter([
        SimpleNamespace(
            errors=[Finding("error", "candidate-invalid", "invalid", "data/source.json")],
            degradations=[
                Finding(
                    "degradation",
                    "candidate-provisional",
                    "provisional",
                    "data/source.json",
                )
            ],
        ),
        SimpleNamespace(errors=[], degradations=[]),
    ])

    class OverlapAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return next(reports)

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/source.json",))},
    )
    monkeypatch.setattr(
        selector_module,
        "finding_owners",
        lambda finding: frozenset({"ci"}),
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", OverlapAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(
        repo,
        baseline,
        repo / "publication-state.json",
    )

    assert source.read_text() == '{"version":"baseline"}\n'
    assert state["mode"] == "fallback"
    assert state["fresh_degraded_surfaces"] == []
    assert state["fallback_surfaces"] == ["ci"]


def _write_operations_fixture(root: Path, source_timestamp: str) -> None:
    ci = root / "data/vllm/ci"
    ci.mkdir(parents=True, exist_ok=True)
    (ci / "operations_v2.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "generated_at": "2026-08-12T12:00:00Z",
                "sources": {
                    "analytics": {
                        "path": "analytics.json",
                        "timestamp": source_timestamp,
                        "timestamp_source": "generated_at",
                    }
                },
            }
        )
    )
    analytics = ci / "analytics.json"
    analytics.write_text("{}\n")
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (ci / "publication_state.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": generated_at,
                "baseline_ref": "0" * 40,
                "mode": "fallback",
                "degraded_surfaces": ["ci"],
                "degraded_since": {"ci": generated_at},
                "fallback_max_age_hours": 36,
                "restored_manifest": {
                    "ci": {
                        "data/vllm/ci/analytics.json": {
                            "bytes": analytics.stat().st_size,
                            "sha256": hashlib.sha256(analytics.read_bytes()).hexdigest(),
                        }
                    }
                },
            }
        )
    )


def test_malformed_fallback_surface_item_is_reported_without_crashing(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "publication-state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "baseline_ref": "0" * 40,
                "mode": "fallback",
                "degraded_surfaces": ["ci", {"surface": "queue"}],
                "degraded_since": {},
                "fallback_max_age_hours": 36,
                "restored_manifest": {},
            }
        )
    )

    audit = DashboardAudit(tmp_path, publication_state_path=state_path)

    assert audit.fallback_surfaces() == frozenset()
    assert [finding.code for finding in audit.report.errors] == [
        "publication-state-invalid"
    ]


def test_tampered_restored_manifest_disables_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_operations_fixture(tmp_path, "2026-08-12T00:00:00Z")
    monkeypatch.setattr(
        audit_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/vllm/ci/analytics.json",))},
    )
    (tmp_path / "data/vllm/ci/analytics.json").write_text('{"tampered":true}\n')

    audit = DashboardAudit(tmp_path)

    assert audit.fallback_surfaces() == frozenset()
    mismatches = [
        finding
        for finding in audit.report.errors
        if finding.code == "publication-fallback-manifest-mismatch"
    ]
    assert len(mismatches) == 1
    assert mismatches[0].context == {
        "surface": "ci",
        "path": "data/vllm/ci/analytics.json",
    }


def _ci_fallback_since_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    original_since: str,
) -> tuple[Path, str, Path, Path]:
    repo = tmp_path / "repo"
    source = repo / "data/source.json"
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.parent.mkdir(parents=True)
    source.write_text('{"version":"baseline"}\n')
    source_bytes = source.read_bytes()
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": original_since,
                "baseline_ref": "0" * 40,
                "mode": "fallback",
                "degraded_surfaces": ["ci"],
                "degraded_since": {"ci": original_since},
                "fallback_max_age_hours": 36,
                "restored_manifest": {
                    "ci": {
                        "data/source.json": {
                            "bytes": len(source_bytes),
                            "sha256": hashlib.sha256(source_bytes).hexdigest(),
                        }
                    }
                },
            }
        )
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "degraded validated baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text('{"version":"candidate"}\n')

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/source.json",))},
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    return repo, baseline, state_path, source


def test_surface_failing_for_ten_days_still_publishes_last_known_good(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Last-known-good data has no age limit: it stays published and labelled."""
    original_since = (datetime.now(timezone.utc) - timedelta(days=10)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    repo, baseline, state_path, source = _ci_fallback_since_repo(
        tmp_path, monkeypatch, original_since
    )

    selector_module.select_publication(
        repo,
        baseline,
        state_path,
        forced_degraded=("ci",),
    )

    published = json.loads(state_path.read_text())
    assert published["mode"] == "fallback"
    assert published["fresh_degraded_surfaces"] == []
    assert published["fallback_surfaces"] == ["ci"]
    assert published["degraded_since"] == {"ci": original_since}
    assert published["fallback_since"] == {"ci": original_since}
    assert "unavailable_surfaces" not in published
    assert published["final_errors"] == []
    assert source.read_text() == '{"version":"baseline"}\n'


@pytest.mark.parametrize("original_since", ["2999-01-01T00:00:00Z", "not-a-time"])
def test_unreadable_fallback_clock_restarts_instead_of_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    original_since: str,
) -> None:
    repo, baseline, state_path, source = _ci_fallback_since_repo(
        tmp_path, monkeypatch, original_since
    )
    monkeypatch.setattr(selector_module, "_baseline_publication_state", lambda *args: {
        **json.loads(state_path.read_text()),
        "fallback_surfaces": ["ci"],
        "fallback_since": {"ci": original_since},
    })

    selector_module.select_publication(
        repo, baseline, state_path, forced_degraded=("ci",)
    )

    published = json.loads(state_path.read_text())
    assert published["mode"] == "fallback"
    assert published["fallback_since"] == {"ci": published["generated_at"]}
    assert "unavailable_surfaces" not in published
    assert source.read_text() == '{"version":"baseline"}\n'


SIX_FALLBACKS = json.loads(
    (Path(__file__).with_name("fixtures") / "publication_state_six_fallbacks.json").read_text()
)


@pytest.mark.parametrize("carried_expiry", [False, True], ids=["plain", "carried-expiry"])
def test_queue_refresh_converges_with_six_surfaces_on_old_last_known_good(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    carried_expiry: bool,
) -> None:
    """The real 2026-12-05 state, aged ten days, publishes in one audit pass.

    ``carried_expiry`` is the same state as the code before the age limit was
    removed left it after 36 hours: every surface declared unavailable for its
    age alone. Those surfaces return to labelled last-known-good data.
    """
    repo = tmp_path / "repo"
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.parent.mkdir(parents=True)
    published = {**SIX_FALLBACKS["publication_state"], "baseline_ref": "0" * 40}
    now = datetime.now(timezone.utc)
    shift = now - timedelta(days=10) - min(
        datetime.fromisoformat(value) for value in published["degraded_since"].values()
    )
    for clocks in ("degraded_since", "fallback_since"):
        published[clocks] = {
            surface: (datetime.fromisoformat(value) + shift).strftime("%Y-%m-%dT%H:%M:%SZ")
            for surface, value in published[clocks].items()
        }
    published["generated_at"] = (now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fallback = published["fallback_surfaces"]
    surfaces = [*published["degraded_surfaces"], "queue"]
    payloads = {
        surface: json.dumps({"surface": surface, "generation": "baseline"}).encode()
        for surface in surfaces
    }
    relative = {surface: f"data/vllm/ci/{surface}.json" for surface in surfaces}
    for surface in surfaces:
        (repo / relative[surface]).write_bytes(payloads[surface])
    state = {
        **published,
        "restored_paths": {surface: [relative[surface]] for surface in fallback},
        "restored_manifest": {
            surface: {relative[surface]: _manifest_descriptor(payloads[surface])}
            for surface in fallback
        },
        "final_degradations": [],
        "candidate_degradations": [],
    }
    if carried_expiry:
        state |= {
            "unavailable_surfaces": fallback,
            "unavailable_since": dict.fromkeys(fallback, published["generated_at"]),
            "unavailable_reasons": dict.fromkeys(fallback, {
                "reason": "last-known-good-expired",
                "codes": ["publication-fallback-expired"],
            }),
        }
    state_path.write_text(json.dumps(state))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "six surfaces on last-known-good data")
    baseline = _git(repo, "rev-parse", "HEAD")
    (repo / relative["queue"]).write_text('{"surface":"queue","generation":"fresh"}\n')
    passes = []

    class FallbackClockAudit(DashboardAudit):
        def audit_publication_surface_files(self) -> None:
            return None

        def run(self):
            passes.append(sorted(self.fallback_surfaces()))
            self.accept_unavailable_surfaces()
            return self.report

    specs = {
        surface: SurfaceSpec(required_paths=(relative[surface],)) for surface in surfaces
    }
    for module in (selector_module, audit_module, surfaces_module):
        monkeypatch.setattr(module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", FallbackClockAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    result = selector_module.select_publication(
        repo, baseline, state_path, refresh_only_surface="queue"
    )

    assert result["mode"] == "mixed"
    assert result["fallback_surfaces"] == fallback
    assert result["fallback_since"] == published["fallback_since"]
    assert result["fresh_degraded_surfaces"] == published["fresh_degraded_surfaces"]
    assert result["final_errors"] == []
    assert "unavailable_surfaces" not in result
    assert json.loads((repo / relative["queue"]).read_text())["generation"] == "fresh"
    assert all(found == fallback for found in passes)
    assert len(passes) <= (4 if carried_expiry else 3)


def test_clean_candidate_recovers_after_a_long_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    source = repo / "data/source.json"
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.parent.mkdir(parents=True)
    source.write_text('{"version":"baseline"}\n')
    source_bytes = source.read_bytes()
    original_since = "2000-01-01T00:00:00Z"
    state_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": original_since,
                "baseline_ref": "0" * 40,
                "mode": "fallback",
                "degraded_surfaces": ["ci"],
                "degraded_since": {"ci": original_since},
                "fallback_max_age_hours": 36,
                "restored_manifest": {
                    "ci": {
                        "data/source.json": {
                            "bytes": len(source_bytes),
                            "sha256": hashlib.sha256(source_bytes).hexdigest(),
                        }
                    }
                },
            }
        )
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "expired fallback baseline")
    baseline = _git(repo, "rev-parse", "HEAD")
    source.write_text('{"version":"fresh-candidate"}\n')

    class CleanAudit:
        def __init__(self, *args, **kwargs):
            self.report = SimpleNamespace(errors=[], degradations=[])

        def audit_publication_surface_files(self) -> None:
            return None

        def run(self) -> SimpleNamespace:
            return SimpleNamespace(errors=[], degradations=[])

    monkeypatch.setattr(
        selector_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/source.json",))},
    )
    monkeypatch.setattr(selector_module, "DashboardAudit", CleanAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    state = selector_module.select_publication(repo, baseline, state_path)

    assert source.read_text() == '{"version":"fresh-candidate"}\n'
    assert state["mode"] == "current"
    assert state["degraded_surfaces"] == []
    assert state["fresh_degraded_surfaces"] == []
    assert state["fallback_surfaces"] == []
    assert state["degraded_since"] == {}
    assert state["fallback_since"] == {}
    assert state["restored_paths"] == {}
    assert state["restored_manifest"] == {}


@pytest.mark.parametrize("source_timestamp", ["2026-08-11T00:00:00Z", "2026-08-02T00:00:00Z"])
def test_stale_source_of_a_fallback_surface_is_a_warning_at_any_age(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_timestamp: str,
) -> None:
    expected_severity = "warning"
    _write_operations_fixture(tmp_path, source_timestamp)
    monkeypatch.setattr(
        audit_module,
        "OPERATIONS_FRESH_SOURCE_KEYS",
        frozenset({"analytics"}),
    )
    monkeypatch.setattr(
        audit_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/vllm/ci/analytics.json",))},
    )
    monkeypatch.setattr(audit_module, "SOURCE_SURFACES", {"analytics": "ci"})

    audit = DashboardAudit(tmp_path)
    audit.audit_operations_v2()
    findings = {
        finding.code: finding
        for finding in audit.report.findings
        if finding.code in {
            "operations-stale-source",
            "operations-stale-source-fallback",
        }
    }

    expected_code = (
        "operations-stale-source-fallback"
        if expected_severity == "warning"
        else "operations-stale-source"
    )
    assert set(findings) == {expected_code}
    assert findings[expected_code].severity == expected_severity
    assert findings[expected_code].context == {"source": "analytics"}


def test_candidate_audit_never_accepts_stale_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_operations_fixture(tmp_path, "2026-08-11T00:00:00Z")
    monkeypatch.setattr(
        audit_module,
        "OPERATIONS_FRESH_SOURCE_KEYS",
        frozenset({"analytics"}),
    )
    monkeypatch.setattr(
        audit_module,
        "SURFACE_SPECS",
        {"ci": SurfaceSpec(required_paths=("data/vllm/ci/analytics.json",))},
    )

    audit = DashboardAudit(tmp_path, allow_publication_fallback=False)
    audit.audit_operations_v2()

    assert "operations-stale-source" in {
        finding.code for finding in audit.report.errors
    }
    assert "operations-stale-source-fallback" not in {
        finding.code for finding in audit.report.warnings
    }


@pytest.mark.parametrize("state", [{"build_state": "passed"}, {"build_state": "failing", "amd_complete": True}])
def test_stale_shard_bases_are_a_routable_ci_surface_error(tmp_path: Path, state: dict) -> None:
    ci = tmp_path / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)
    (ci / "shard_bases.json").write_text(
        json.dumps(["active sharded group", "removed sharded group"])
    )
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": [
                    "active sharded group",
                    "removed sharded group",
                ],
                "pipelines": {
                    "amd": ["active sharded group", "removed sharded group"],
                    "upstream": [],
                },
                "definitions": [],
                "evidence": {
                    "pipeline": "amd",
                    "build_number": 100,
                    "build_commit": "a" * 40,
                    **state,
                    "roster_complete": True,
                    "result_file": "2026-08-12_amd.jsonl",
                    "job_names": ["mi300_1: Active Sharded Group 1"],
                },
            }
        )
    )
    (results / "2026-08-12_amd.jsonl").write_text(
        json.dumps({"job_name": "mi300_1: Active Sharded Group 1"}) + "\n"
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    finding = next(
        finding
        for finding in audit.report.degradations
        if finding.code == "shard-bases-unused"
    )
    assert finding.path == "data/vllm/ci/shard_bases.json"
    assert finding_surfaces(finding) == frozenset({"ci_core"})
    assert "removed sharded group" in finding.message


@pytest.mark.parametrize(("catalog_bases", "rejected"), [([], False), (["sharded group"], True)])
def test_empty_shard_bases_are_valid_only_when_the_catalog_has_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog_bases: list[str],
    rejected: bool,
) -> None:
    """Upstream moving every %N step to automatic sharding must not block publication."""
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "shard_bases.json").write_text("[]")
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": catalog_bases,
                "pipelines": {"amd": catalog_bases, "upstream": []},
                "definitions": [],
                "evidence": {},
            }
        )
    )
    monkeypatch.setattr(
        audit_module,
        "SURFACE_SPECS",
        {
            "ci_core": SurfaceSpec(
                required_paths=("data/vllm/ci/shard_bases.json",),
                optional_paths=("data/vllm/ci/shard_base_catalog.json",),
            )
        },
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_publication_surface_files()

    assert ("publication-source-shape" in {f.code for f in audit.report.errors}) is rejected


def test_missing_shard_catalog_skips_unsafe_cross_pipeline_audit(tmp_path: Path) -> None:
    ci = tmp_path / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)
    (ci / "shard_bases.json").write_text(
        json.dumps(["unknown pipeline sharded group"])
    )
    (results / "2026-08-12_amd.jsonl").write_text(
        json.dumps({"job_name": "mi300_1: Different Group"}) + "\n"
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert not audit.report.errors
    assert {finding.code for finding in audit.report.warnings} == {
        "shard-base-catalog-missing"
    }


def test_upstream_only_shard_base_is_not_required_in_amd_evidence(tmp_path: Path) -> None:
    ci = tmp_path / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)
    (ci / "shard_bases.json").write_text(
        json.dumps(["amd sharded group", "humming eval (h100)"])
    )
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": [
                    "amd sharded group",
                    "humming eval (h100)",
                ],
                "pipelines": {
                    "amd": ["amd sharded group"],
                    "upstream": ["humming eval (h100)"],
                },
                "definitions": [],
                "evidence": {
                    "pipeline": "amd",
                    "build_number": 100,
                    "build_commit": "a" * 40,
                    "build_state": "passed",
                    "roster_complete": True,
                    "result_file": "2026-08-12_amd.jsonl",
                    "job_names": ["mi300_1: AMD Sharded Group 1"],
                },
            }
        )
    )
    (results / "2026-08-12_amd.jsonl").write_text(
        json.dumps({"job_name": "mi300_1: AMD Sharded Group 1"}) + "\n"
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert "shard-bases-unused" not in {
        finding.code for finding in audit.report.errors
    }


def test_shard_audit_uses_completed_evidence_file_not_newer_partial_file(
    tmp_path: Path,
) -> None:
    ci = tmp_path / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)
    (ci / "shard_bases.json").write_text(json.dumps(["completed group"]))
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": ["completed group"],
                "pipelines": {"amd": ["completed group"], "upstream": []},
                "definitions": [],
                "evidence": {
                    "pipeline": "amd",
                    "build_number": 100,
                    "build_commit": "a" * 40,
                    "build_state": "passed",
                    "roster_complete": True,
                    "result_file": "2026-08-11_amd.jsonl",
                    "job_names": ["mi300_1: Completed Group 1"],
                },
            }
        )
    )
    (results / "2026-08-11_amd.jsonl").write_text(
        json.dumps({"job_name": "mi300_1: Parsed Different Group"}) + "\n"
    )
    (results / "2026-08-12_amd.jsonl").write_text(
        json.dumps({"job_name": "mi300_1: Still Running"}) + "\n"
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert not audit.report.errors


def test_unavailable_shard_evidence_is_liveness_safe(tmp_path: Path) -> None:
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "shard_bases.json").write_text(json.dumps(["scheduled group"]))
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": ["scheduled group"],
                "pipelines": {"amd": ["scheduled group"], "upstream": []},
                "definitions": [],
                "evidence": {
                    "pipeline": "amd",
                    "build_number": 0,
                    "build_commit": "",
                    "build_state": "unavailable",
                    "roster_complete": False,
                    "result_file": "",
                    "job_names": [],
                },
            }
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert not audit.report.errors
    assert {finding.code for finding in audit.report.warnings} == {
        "shard-evidence-unavailable"
    }


@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {
            "pipeline": "amd",
            "build_number": 0,
            "build_commit": "a" * 40,
            "build_state": "unavailable",
            "roster_complete": False,
            "result_file": "",
            "job_names": [],
        },
        {
            "pipeline": "amd",
            "build_number": 101,
            "build_commit": "a" * 40,
            "build_state": "running",
            "roster_complete": False,
            "result_file": "2026-08-12_amd.jsonl",
            "job_names": ["mi300_1: Scheduled Group 1"],
        },
        {
            "pipeline": "amd",
            "build_number": 101,
            "build_commit": "a" * 40,
            "build_state": "running",
            "roster_complete": "false",
            "result_file": "",
            "job_names": ["mi300_1: Scheduled Group 1"],
        },
        {
            "pipeline": "amd",
            "build_number": 101,
            "build_commit": "a" * 40,
            "build_state": "running",
            "roster_complete": True,
            "result_file": "2026-08-12_amd.jsonl",
            "job_names": ["mi300_1: Scheduled Group 1"],
        },
        {
            "pipeline": "amd",
            "build_number": 101,
            "build_commit": "a" * 40,
            "build_state": "passed",
            "roster_complete": True,
            "result_file": "../2026-08-12_amd.jsonl",
            "job_names": ["mi300_1: Scheduled Group 1"],
        },
    ],
)
def test_invalid_shard_evidence_union_is_rejected(
    tmp_path: Path,
    evidence: dict,
) -> None:
    ci = tmp_path / "data/vllm/ci"
    ci.mkdir(parents=True)
    (ci / "shard_bases.json").write_text(json.dumps(["scheduled group"]))
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": ["scheduled group"],
                "pipelines": {"amd": ["scheduled group"], "upstream": []},
                "definitions": [],
                "evidence": evidence,
            }
        )
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert {finding.code for finding in audit.report.errors} == {
        "publication-source-shape"
    }
    assert not audit.report.warnings


def test_nonterminal_shard_evidence_is_a_warning_not_an_error(tmp_path: Path) -> None:
    ci = tmp_path / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)
    (ci / "shard_bases.json").write_text(json.dumps(["scheduled group"]))
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": ["scheduled group"],
                "pipelines": {"amd": ["scheduled group"], "upstream": []},
                "definitions": [],
                "evidence": {
                    "pipeline": "amd",
                    "build_number": 101,
                    "build_commit": "a" * 40,
                    "build_state": "running",
                    "roster_complete": False,
                    "result_file": "",
                    "job_names": ["mi300_1: Scheduled Group 1"],
                },
            }
        )
    )
    (results / "2026-08-12_amd.jsonl").write_text(
        json.dumps({"job_name": "mi300_1: Other Group"}) + "\n"
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert not audit.report.errors
    assert {finding.code for finding in audit.report.warnings} == {
        "shard-evidence-provisional"
    }


def test_optional_amd_shard_absence_is_a_warning(tmp_path: Path) -> None:
    ci = tmp_path / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)
    (ci / "shard_bases.json").write_text(json.dumps(["optional group"]))
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": ["optional group"],
                "pipelines": {"amd": ["optional group"], "upstream": []},
                "definitions": [
                    {
                        "base": "optional group",
                        "pipeline": "amd",
                        "optional": True,
                    }
                ],
                "evidence": {
                    "pipeline": "amd",
                    "build_number": 101,
                    "build_commit": "a" * 40,
                    "build_state": "passed",
                    "roster_complete": True,
                    "result_file": "2026-08-12_amd.jsonl",
                    "job_names": ["mi300_1: Other Group"],
                },
            }
        )
    )
    (results / "2026-08-12_amd.jsonl").write_text(
        json.dumps({"job_name": "mi300_1: Other Group"}) + "\n"
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert not audit.report.errors
    assert {finding.code for finding in audit.report.warnings} == {
        "shard-bases-optional-unobserved"
    }


def test_shard_source_must_match_completed_evidence_commit(tmp_path: Path) -> None:
    ci = tmp_path / "data/vllm/ci"
    results = ci / "test_results"
    results.mkdir(parents=True)
    (ci / "shard_bases.json").write_text(json.dumps(["completed group"]))
    (ci / "shard_base_catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": {"commit_sha": "a" * 40},
                "normalization_bases": ["completed group"],
                "pipelines": {"amd": ["completed group"], "upstream": []},
                "definitions": [],
                "evidence": {
                    "pipeline": "amd",
                    "build_number": 101,
                    "build_commit": "b" * 40,
                    "build_state": "passed",
                    "roster_complete": True,
                    "result_file": "2026-08-12_amd.jsonl",
                    "job_names": ["mi300_1: Completed Group 1"],
                },
            }
        )
    )
    (results / "2026-08-12_amd.jsonl").write_text(
        json.dumps({"job_name": "mi300_1: Completed Group 1"}) + "\n"
    )

    audit = DashboardAudit(tmp_path)
    audit.audit_shard_bases()

    assert audit.report.errors == []
    assert {finding.code for finding in audit.report.degradations} == {
        "shard-config-evidence-mismatch"
    }


@pytest.mark.parametrize("retired", sorted(surfaces_module.RETIRED_SURFACES))
def test_v5_retired_failure_is_verified_then_cleared_without_stale_alert(tmp_path, retired):
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries = {}
    for relative in surfaces_module.PRE_VIEW_RETIREMENT_SURFACE_SPECS[retired].required_paths:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"path": relative}) + "\n")
        entries[relative] = _manifest_descriptor(path.read_bytes())
    failure = {"schema_version": 1, "surface": retired,
               "collector": "retired.py", "step": "Retired collector",
               "reason_class": "command-error", "exit_code": 1, "details": {}}
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "schema_version": 2, "surface_contract_version": 5,
        "generated_at": since, "baseline_ref": "0"*40, "mode": "fallback",
        "degraded_surfaces": [retired], "fresh_degraded_surfaces": [],
        "fallback_surfaces": [retired], "degraded_since": {retired: since},
        "fallback_since": {retired: since}, "fallback_max_age_hours": 36,
        "restored_manifest": {retired: entries}, "restored_paths": {retired: sorted(entries)},
        "collector_failures": [failure], "incident_policy": {"alert": True},
    }))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "retired v5 evidence")
    baseline = _git(repo, "rev-parse", "HEAD")
    migrated = selector_module._baseline_publication_state(repo, baseline, state_path)
    assert migrated["surface_contract_version"] == surfaces_module.SURFACE_CONTRACT_VERSION
    assert migrated["mode"] == "current"
    assert migrated["fallback_surfaces"] == []
    assert migrated["collector_failures"] == []
    assert migrated["degraded_since"] == migrated["restored_manifest"] == {}
    assert migrated["incident_policy"]["alert"] is False
    # Retiring a producer must not accept a corrupted old byte proof.
    damaged = json.loads(state_path.read_text())
    first = next(iter(entries))
    damaged["restored_manifest"][retired][first]["sha256"] = "0"*64
    state_path.write_text(json.dumps(damaged))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "corrupted retired proof")
    with pytest.raises(RuntimeError, match="manifest"):
        selector_module._baseline_publication_state(repo, _git(repo, "rev-parse", "HEAD"), state_path)


def test_retirement_does_not_escalate_a_surviving_first_transient_failure(tmp_path):
    repo = tmp_path / "repo"
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    surfaces = ["ci_hotness", "ci_analytics"]
    manifests = {}
    failures = []
    for surface in surfaces:
        entries = {}
        for relative in surfaces_module.PRE_VIEW_RETIREMENT_SURFACE_SPECS[surface].required_paths:
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"path": relative}) + "\n")
            entries[relative] = _manifest_descriptor(path.read_bytes())
        manifests[surface] = entries
        failures.append({"schema_version": 1, "surface": surface, "collector": "collector.py",
                         "step": surface, "reason_class": "command-error" if surface == "ci_hotness" else "network",
                         "exit_code": 1, "details": {}})
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.write_text(json.dumps({
        "schema_version": 2, "surface_contract_version": 5, "generated_at": since,
        "baseline_ref": "0"*40, "mode": "fallback", "fallback_max_age_hours": 36,
        "degraded_surfaces": surfaces, "fresh_degraded_surfaces": [], "fallback_surfaces": surfaces,
        "degraded_since": {surface: since for surface in surfaces},
        "fallback_since": {surface: since for surface in surfaces},
        "restored_manifest": manifests, "restored_paths": {surface: sorted(entries) for surface, entries in manifests.items()},
        "collector_failures": failures, "incident_policy": {"alert": True},
        "candidate_errors": [{"code": "publication-collector-failed", "surfaces": [surface]} for surface in surfaces],
    }))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "mixed retired and transient evidence")
    state = selector_module._baseline_publication_state(repo, _git(repo, "rev-parse", "HEAD"), state_path)
    assert state["fallback_surfaces"] == ["ci_analytics"]
    assert state["collector_incident_policy"]["alert"] is False
    assert state["incident_policy"]["alert"] is False
    assert state["collector_incident_policy"]["max_observed_streak"] == 1
    assert state["candidate_errors"] == [{"code": "publication-collector-failed", "surfaces": ["ci_analytics"]}]


def _write_v6_runtime_parity_fallback(repo):
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entries = {}
    spec = surfaces_module.PRE_RUNTIME_PARITY_SURFACE_SPECS["ci_core"]
    for relative in (*spec.required_paths, "data/vllm/ci/test_results/2026-10-08_amd.jsonl"):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"path": relative}) + "\n")
        entries[relative] = _manifest_descriptor(path.read_bytes())
    state = {"schema_version": 2, "surface_contract_version": 6,
        "generated_at": since, "baseline_ref": "0" * 40, "mode": "fallback",
        "degraded_surfaces": ["ci_core"], "fresh_degraded_surfaces": [],
        "fallback_surfaces": ["ci_core"], "degraded_since": {"ci_core": since},
        "fallback_since": {"ci_core": since}, "fallback_max_age_hours": 36,
        "restored_manifest": {"ci_core": entries}, "restored_paths": {"ci_core": sorted(entries)}}
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.write_text(json.dumps(state))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "exact v6 runtime parity fallback")
    return state_path, state


def test_runtime_parity_retirement_validates_v6_bytes_and_preserves_fallback_clock(tmp_path):
    repo = tmp_path / "repo"
    state_path, original = _write_v6_runtime_parity_fallback(repo)
    retired = surfaces_module.RETIRED_RUNTIME_PARITY_PATHS
    assert retired <= set(surfaces_module.PRE_RUNTIME_PARITY_SURFACE_SPECS["ci_core"].required_paths)
    assert retired <= set(surfaces_module.PRE_VIEW_RETIREMENT_SURFACE_SPECS["ci_core"].required_paths)
    assert not retired & set(surfaces_module.SURFACE_SPECS["ci_core"].required_paths)
    old_audit = DashboardAudit(repo)
    assert old_audit.fallback_surfaces() == frozenset({"ci_core"})
    assert not old_audit.report.errors
    migrated = selector_module._baseline_publication_state(repo, _git(repo, "rev-parse", "HEAD"), state_path)
    assert migrated["surface_contract_version"] == 9
    for field in ("generated_at", "fallback_since", "degraded_since", "fallback_surfaces", "mode"):
        assert migrated[field] == original[field]
    old_entries = original["restored_manifest"]["ci_core"]
    assert migrated["restored_manifest"]["ci_core"] == {
        path: row for path, row in old_entries.items()
        if path not in retired | surfaces_module.RETIRED_TICKETING_PATHS}
    # A new proof owns only supported files even while old bytes await purge.
    state_path.write_text(json.dumps(migrated))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "exact v9 owned-file projection")
    current_audit = DashboardAudit(repo)
    assert current_audit.fallback_surfaces() == frozenset({"ci_core"})
    assert not current_audit.report.errors


@pytest.mark.parametrize("tamper", ("hash", "missing", "extra", "paths"))
def test_runtime_parity_retirement_never_discards_a_corrupt_v6_restore_proof(tmp_path, tamper):
    repo = tmp_path / "repo"
    state_path, state = _write_v6_runtime_parity_fallback(repo)
    retired = "data/vllm/ci/parity_report.json"
    if tamper == "hash":
        state["restored_manifest"]["ci_core"][retired]["sha256"] = "0" * 64
    elif tamper == "missing":
        state["restored_manifest"]["ci_core"].pop(retired)
        state["restored_paths"]["ci_core"].remove(retired)
    elif tamper == "extra":
        state["restored_manifest"]["ci_core"]["data/unowned.json"] = _manifest_descriptor(b"{}\n")
        state["restored_paths"]["ci_core"].append("data/unowned.json")
        state["restored_paths"]["ci_core"].sort()
    else:
        state["restored_paths"]["ci_core"].remove(retired)
    state_path.write_text(json.dumps(state))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "corrupt historical proof")
    with pytest.raises(RuntimeError, match="manifest|paths"):
        selector_module._baseline_publication_state(repo, _git(repo, "rev-parse", "HEAD"), state_path)
    audit = DashboardAudit(repo)
    assert audit.fallback_surfaces() == frozenset()
    assert audit.report.errors


def _write_current_retry_cohort(repo, number, *, active_retry):
    from collect_ci import _current_scope_results, _scope_nightly_build
    from vllm.ci.analyzer import compute_build_summary
    from vllm.ci.models import TestResult
    from vllm.ci.nightly_latency import build_current_nightly_latency
    from vllm.collect_amd_test_matrix import RAW_YAML_URL_TEMPLATE, build_buildkite_job_index, build_matrix, parse_main_ci_steps
    from vllm.main_ci_definitions import MainCISnapshot

    output = repo / "data/vllm/ci"
    (output / "test_results").mkdir(parents=True, exist_ok=True)
    date = "2026-10-07" if number == 93244 else "2026-10-08"
    url = f"https://buildkite.com/vllm/ci/builds/{number}"
    snapshot = MainCISnapshot("a" * 40, {
        ".buildkite/ci_config.yaml": {"job_dirs": [".buildkite/test_areas"]},
        ".buildkite/test_areas/shared.yaml": {"steps": [{"key": "shared",
            "label": ":nvidia: (H100) Shared workload", "device": "h100",
            "commands": ["pytest tests/shared.py"],
            "mirror": {"amd": {"label": ":amd: (MI300) Shared workload", "device": "mi300_1"}}}]},
    }, "2026-10-09T01:00:00Z", "b" * 40)
    jobs = [{"type": "script", "id": f"00000000-0000-4000-8000-00000000000{index}",
        "name": label, "state": "passed", "agent_queue": queue}
        for index, label, queue in ((1, ":amd: (MI300) Shared workload", "amd_mi300_1"),
                                   (2, ":nvidia: (H100) Shared workload", "gpu_1"))]
    build = {"number": number, "commit": "a" * 40, "branch": "main", "state": "passed",
        "message": "Full CI run - nightly", "web_url": url,
        "created_at": date + "T06:00:00Z", "finished_at": date + "T08:00:00Z", "jobs": jobs}
    results = [TestResult(test_id="__job_level__", name="__job_level__", classname="", status="passed",
        duration_secs=0.0, failure_message="", job_name=job["name"], job_id=job["id"], step_id="",
        build_number=number, pipeline="ci", date=date) for job in jobs]
    scoped_results = {}
    health = {"generated_at": "2026-10-09T01:00:00Z", "hardware_scope": "amd_mi_gpu", "job_scope": "amd_gpu"}
    from unittest.mock import patch
    for side in ("amd",):
        with patch("vllm.main_ci_definitions.runtime_snapshot", return_value=snapshot), patch("collect_ci._SOURCE_SCOPE_INDEXES", {}):
            scoped = _scope_nightly_build(json.loads(json.dumps(build)), side)
        scoped_results[side] = _current_scope_results(results, side, scoped)
        summary = compute_build_summary(scoped, scoped_results[side], side).to_dict()
        health[side] = {"latest_build": summary, "latest_test_signal_build": summary,
            "latest_pipeline_build": {**summary, "build_number": 93523,
                "build_url": "https://buildkite.com/vllm/ci/builds/93523", "date": "2026-10-08",
                "created_at": "2026-10-08T06:00:00Z", "active_retry": active_retry,
                "state": "running" if active_retry else "passed", "has_test_results": not active_retry}}
        (output / f"test_results/{date}_{side}.jsonl").write_text(
            "".join(json.dumps(row.to_dict()) + "\n" for row in scoped_results[side]))
    steps, arches = parse_main_ci_steps(snapshot)
    matrix = build_matrix(steps, arches, build_buildkite_job_index(build, []), build, {}, {}, [], RAW_YAML_URL_TEMPLATE.format(commit=snapshot.commit_sha))
    matrix["source"].update(pipeline="ci", definition_source="main_ci_inline_and_native_amd",
        commit_sha=snapshot.commit_sha, runtime_source_commit_sha=snapshot.commit_sha,
        job_scope="amd_gpu", hardware_scope="amd_mi_gpu")
    normalized = {**build, "jobs": [{"job_id": job["id"], "name": job["name"], "raw_name": job["name"],
        "q": job["agent_queue"], "state": "passed", "url": url + "#" + job["id"],
        "started_at": build["created_at"], "finished_at": build["finished_at"]} for job in jobs if job["agent_queue"].startswith("amd_mi")]}
    builds = [normalized]
    if active_retry:
        builds.insert(0, {**normalized, "number": 93523, "state": "running", "finished_at": None,
            "created_at": "2026-10-08T06:00:00Z", "web_url": "https://buildkite.com/vllm/ci/builds/93523"})
    analytics = {"ci": {"builds": builds, "job_scope": "amd_gpu", "hardware_scope": "amd_mi_gpu",
        "current_nightly_latency": build_current_nightly_latency(builds, generated_at=health["generated_at"], source_available=True)}}
    for filename, payload in (("ci_health.json", health), ("analytics.json", analytics), ("amd_test_matrix.json", matrix)):
        (output / filename).write_text(json.dumps(payload))
    return output


@pytest.mark.parametrize("baseline_kind,tamper", [
    ("legacy", None), ("current", None),
    ("legacy", "health_commit"), ("current", "health_commit"),
    ("legacy", "result_job"), ("current", "result_job"),
    ("legacy", "missing_terminal"), ("current", "missing_terminal"),
    ("current", "derived_failure"),
])
def test_retry_publishes_only_strict_current_completed_cohort_or_recovers_atomically(tmp_path, monkeypatch, baseline_kind, tamper):
    repo = tmp_path / "repo"
    output = _write_current_retry_cohort(repo, 93523, active_retry=False)
    if baseline_kind == "legacy":
        health = json.loads((output / "ci_health.json").read_text())
        health["amd"]["latest_build"].update(build_number=14276, build_url="https://buildkite.com/vllm/amd-ci/builds/14276")
        (output / "ci_health.json").write_text(json.dumps(health))
        (output / "amd_test_matrix.json").write_text(json.dumps({"source": {"latest_build_number": 14276}}))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "immutable previous completed publication")
    baseline = _git(repo, "rev-parse", "HEAD")
    _write_current_retry_cohort(repo, 93244, active_retry=True)
    if tamper == "health_commit":
        path = output / "ci_health.json"
        payload = json.loads(path.read_text())
        payload["amd"]["latest_build"]["commit"] = "b" * 12
        path.write_text(json.dumps(payload))
    elif tamper == "result_job":
        path = output / "test_results/2026-10-07_amd.jsonl"
        row = json.loads(path.read_text())
        row["job_id"] = "foreign-job"
        path.write_text(json.dumps(row) + "\n")
    elif tamper == "missing_terminal":
        path = output / "analytics.json"
        payload = json.loads(path.read_text())
        payload["ci"]["builds"] = payload["ci"]["builds"][:1]
        path.write_text(json.dumps(payload))
    specs = {
        "ci_core": SurfaceSpec(required_paths=(selector_module.CI_HEALTH_PATH,
            "data/vllm/ci/amd_test_matrix.json"),
            globs=("data/vllm/ci/test_results/*_amd.jsonl",)),
        "ci_analytics": SurfaceSpec(required_paths=("data/vllm/ci/analytics.json",)),
    }
    generations = []

    class StrictCurrentCohortAudit(DashboardAudit):
        def audit_root_test_results(self):
            pass

        def audit_shard_bases(self):
            pass

        def audit_analytics(self):
            self.audit_current_completed_ci_transaction()
            analytics = self.load_json("data/vllm/ci/analytics.json")
            self.audit_current_nightly_latency(analytics["ci"]["current_nightly_latency"], "data/vllm/ci/analytics.json", source_builds=analytics["ci"]["builds"])

        def run(self):
            self.audit_ci_health()
            self.audit_analytics()
            self.audit_amd_matrix()
            signal = self.load_json(selector_module.CI_HEALTH_PATH)["amd"]["latest_build"]["build_number"]
            generations.append(signal)
            if tamper == "derived_failure" and signal == 93244:
                self.error("matrix-summary", "Derived current grid failed validation", "data/vllm/ci/amd_test_matrix.json")
            return self.report

    monkeypatch.setattr(selector_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(audit_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(surfaces_module, "SURFACE_SPECS", specs)
    monkeypatch.setattr(selector_module, "DashboardAudit", StrictCurrentCohortAudit)
    monkeypatch.setattr(selector_module, "_rebuild_operations", lambda root: None)
    state_path = output / "publication_state.json"
    if tamper is not None and baseline_kind == "legacy":
        with pytest.raises(RuntimeError):
            selector_module.select_publication(repo, baseline, state_path)
        assert json.loads(state_path.read_text())["mode"] == "blocked"
    else:
        state = selector_module.select_publication(repo, baseline, state_path)
        assert state["upstream_retry_observations"]
        if tamper is None:
            assert state["mode"] == "current"
            assert state["fallback_surfaces"] == []
            assert state["restored_paths"] == {}
            assert state["candidate_errors"] == []
            assert generations == [93244]
            assert json.loads((output / "ci_health.json").read_text())["amd"]["latest_pipeline_build"]["active_retry"] is True
        else:
            assert state["fallback_surfaces"] == ["ci_analytics", "ci_core"]
            assert state["mode"] == "fallback"
            assert generations[-1] == 93523
            assert state["final_errors"] == []


def _write_v7_parity_override_fallback(repo, *, include_override):
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    spec = surfaces_module.PRE_PARITY_OVERRIDES_SURFACE_SPECS["ci_core"]
    paths = [*spec.required_paths, "data/vllm/ci/test_results/2026-10-08_amd.jsonl"]
    if include_override:
        paths.append("data/vllm/ci/parity_key_overrides.json")
    entries = {}
    for relative in paths:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"path": relative}) + "\n")
        entries[relative] = _manifest_descriptor(path.read_bytes())
    state = {"schema_version": 2, "surface_contract_version": 7,
        "generated_at": since, "baseline_ref": "0" * 40, "mode": "fallback",
        "degraded_surfaces": ["ci_core"], "fresh_degraded_surfaces": [],
        "fallback_surfaces": ["ci_core"], "degraded_since": {"ci_core": since},
        "fallback_since": {"ci_core": since}, "fallback_max_age_hours": 36,
        "restored_manifest": {"ci_core": entries}, "restored_paths": {"ci_core": sorted(entries)}}
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.write_text(json.dumps(state))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "exact v7 optional parity override proof")
    return state_path, state


@pytest.mark.parametrize("include_override", [False, True])
def test_parity_override_retirement_validates_exact_v7_optional_inventory_and_keeps_clocks(tmp_path, include_override):
    repo = tmp_path / "repo"
    state_path, original = _write_v7_parity_override_fallback(repo, include_override=include_override)
    old_audit = DashboardAudit(repo)
    assert old_audit.fallback_surfaces() == frozenset({"ci_core"})
    assert not old_audit.report.errors
    migrated = selector_module._baseline_publication_state(repo, _git(repo, "rev-parse", "HEAD"), state_path)
    assert migrated["surface_contract_version"] == 9
    for field in ("generated_at", "fallback_since", "degraded_since", "fallback_surfaces", "mode"):
        assert migrated[field] == original[field]
    assert migrated["restored_manifest"]["ci_core"] == {
        path: descriptor for path, descriptor in original["restored_manifest"]["ci_core"].items()
        if path not in surfaces_module.RETIRED_PARITY_OVERRIDE_PATHS | surfaces_module.RETIRED_TICKETING_PATHS}
    assert not surfaces_module.RETIRED_PARITY_OVERRIDE_PATHS & set(migrated["restored_paths"]["ci_core"])
    # Active proof remains exact while obsolete bytes await the workflow's
    # post-selection purge. They never acquire a current owner again.
    state_path.write_text(json.dumps(migrated))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "exact supported v9 projection")
    current_audit = DashboardAudit(repo)
    assert current_audit.fallback_surfaces() == frozenset({"ci_core"})
    assert not current_audit.report.errors


@pytest.mark.parametrize("tamper", ["hash", "bytes", "missing", "extra", "paths"])
def test_parity_override_retirement_cannot_hide_bad_v7_bytes_or_optional_path_proof(tmp_path, tamper):
    repo = tmp_path / "repo"
    state_path, state = _write_v7_parity_override_fallback(repo, include_override=True)
    retired = "data/vllm/ci/parity_key_overrides.json"
    entries = state["restored_manifest"]["ci_core"]
    if tamper == "hash":
        entries[retired]["sha256"] = "0" * 64
    elif tamper == "bytes":
        entries[retired]["bytes"] += 1
    elif tamper == "missing":
        entries.pop(retired)
        state["restored_paths"]["ci_core"].remove(retired)
    elif tamper == "extra":
        entries["data/unowned.json"] = _manifest_descriptor(b"{}\n")
        state["restored_paths"]["ci_core"].append("data/unowned.json")
        state["restored_paths"]["ci_core"].sort()
    else:
        state["restored_paths"]["ci_core"].remove(retired)
    state_path.write_text(json.dumps(state))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "corrupt v7 optional override proof")
    with pytest.raises(RuntimeError, match="manifest|paths"):
        selector_module._baseline_publication_state(repo, _git(repo, "rev-parse", "HEAD"), state_path)
    audit = DashboardAudit(repo)
    assert audit.fallback_surfaces() == frozenset()
    assert audit.report.errors


@pytest.mark.parametrize("corrupt_override", [False, True])
def test_v6_runtime_parity_and_optional_override_retire_only_after_full_old_proof(tmp_path, corrupt_override):
    repo = tmp_path / "repo"
    state_path, original = _write_v6_runtime_parity_fallback(repo)
    retired_override = "data/vllm/ci/parity_key_overrides.json"
    path = repo / retired_override
    path.write_text('{"old_group":"old_override"}\n')
    entries = original["restored_manifest"]["ci_core"]
    entries[retired_override] = _manifest_descriptor(path.read_bytes())
    original["restored_paths"]["ci_core"] = sorted(entries)
    if corrupt_override:
        entries[retired_override]["sha256"] = "0" * 64
    state_path.write_text(json.dumps(original))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v6 optional override source bytes")
    ref = _git(repo, "rev-parse", "HEAD")
    if corrupt_override:
        with pytest.raises(RuntimeError, match="manifest"):
            selector_module._baseline_publication_state(repo, ref, state_path)
        return
    migrated = selector_module._baseline_publication_state(repo, ref, state_path)
    assert migrated["surface_contract_version"] == 9
    retired = (surfaces_module.RETIRED_RUNTIME_PARITY_PATHS | surfaces_module.RETIRED_PARITY_OVERRIDE_PATHS
               | surfaces_module.RETIRED_TICKETING_PATHS)
    assert migrated["restored_manifest"]["ci_core"] == {
        relative: descriptor for relative, descriptor in entries.items() if relative not in retired}
    for field in ("generated_at", "fallback_since", "degraded_since", "fallback_surfaces", "mode"):
        assert migrated[field] == original[field]


def _write_v8_ticketing_fallback(repo):
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifests = {}
    for surface, extra in (("ci_core", ["data/vllm/ci/test_results/2026-10-08_amd.jsonl",
                                        "data/vllm/ci/ci_ownership.json"]),
                           ("queue", ["data/vllm/ci/open_queue_issues.json"]),
                           ("queue_omni", ["data/vllm/ci/open_omni_surge_issues.json"])):
        spec = surfaces_module.PRE_TICKETING_RETIREMENT_SURFACE_SPECS[surface]
        entries = {}
        for relative in (*spec.required_paths, *extra):
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"path": relative}) + "\n")
            entries[relative] = _manifest_descriptor(path.read_bytes())
        manifests[surface] = entries
    surfaces = sorted(manifests)
    state = {"schema_version": 2, "surface_contract_version": 8,
        "generated_at": since, "baseline_ref": "0" * 40, "mode": "fallback",
        "degraded_surfaces": surfaces, "fresh_degraded_surfaces": [],
        "fallback_surfaces": surfaces, "degraded_since": dict.fromkeys(surfaces, since),
        "fallback_since": dict.fromkeys(surfaces, since), "fallback_max_age_hours": 36,
        "restored_manifest": manifests,
        "restored_paths": {surface: sorted(entries) for surface, entries in manifests.items()}}
    state_path = repo / "data/vllm/ci/publication_state.json"
    state_path.write_text(json.dumps(state))
    _git(repo, "init")
    _git(repo, "config", "user.email", "publication-test@example.com")
    _git(repo, "config", "user.name", "Publication Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "exact v8 ticketing proof")
    return state_path, state


def test_ticketing_retirement_validates_exact_v8_inventory_and_keeps_clocks(tmp_path):
    retired = surfaces_module.RETIRED_TICKETING_PATHS
    assert "data/vllm/ci/ownership_config_parity.json" in (
        surfaces_module.PRE_TICKETING_RETIREMENT_SURFACE_SPECS["ci_core"].required_paths)
    for spec in surfaces_module.SURFACE_SPECS.values():
        assert not retired & {*spec.required_paths, *spec.optional_paths}
    repo = tmp_path / "repo"
    state_path, original = _write_v8_ticketing_fallback(repo)

    migrated = selector_module._baseline_publication_state(repo, _git(repo, "rev-parse", "HEAD"), state_path)

    assert migrated["surface_contract_version"] == 9
    for field in ("generated_at", "fallback_since", "degraded_since", "fallback_surfaces", "mode"):
        assert migrated[field] == original[field]
    for surface, entries in original["restored_manifest"].items():
        assert migrated["restored_manifest"][surface] == {
            path: row for path, row in entries.items() if path not in retired}
        assert not retired & set(migrated["restored_paths"][surface])


def test_ticketing_retirement_cannot_hide_bad_v8_bytes(tmp_path):
    repo = tmp_path / "repo"
    state_path, state = _write_v8_ticketing_fallback(repo)
    state["restored_manifest"]["ci_core"]["data/vllm/ci/ownership_config_parity.json"]["sha256"] = "0" * 64
    state_path.write_text(json.dumps(state))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "corrupt v8 ticketing proof")
    with pytest.raises(RuntimeError, match="manifest"):
        selector_module._baseline_publication_state(repo, _git(repo, "rev-parse", "HEAD"), state_path)


_EMITTERS = frozenset({"error", "degradation"})


def _audit_finding_codes() -> tuple[set[str], list[str]]:
    """Every error or degradation code the dashboard audit can emit.

    A code expression is a template of literal parts and parameters of its
    enclosing function. A template with parameters makes that function a code
    wrapper, whose call sites are expanded in turn until every template is
    literal. Returns the codes and every emission that could not be resolved.
    """
    import ast

    tree = ast.parse((ROOT / "scripts/vllm/audit_dashboard_data.py").read_text())
    functions: list[tuple[ast.FunctionDef, tuple[ast.FunctionDef, ...]]] = []

    def collect(node: ast.AST, scopes: tuple[ast.FunctionDef, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef):
                functions.append((child, scopes))
                collect(child, (*scopes, child))
            else:
                collect(child, scopes)

    collect(tree, ())
    by_name: dict[str, list[ast.FunctionDef]] = {}
    for function, _ in functions:
        by_name.setdefault(function.name, []).append(function)

    def own_calls(function: ast.FunctionDef):
        pending = list(function.body)
        while pending:
            node = pending.pop()
            if isinstance(node, ast.FunctionDef):
                continue
            if isinstance(node, ast.Call):
                yield node
            pending.extend(ast.iter_child_nodes(node))

    def params(function: ast.FunctionDef) -> list[str]:
        args = function.args
        return [arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)]

    def template(expr: ast.AST, function: ast.FunctionDef):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return (expr.value,)
        if isinstance(expr, ast.Name) and expr.id in params(function):
            return (("param", expr.id),)
        if isinstance(expr, ast.JoinedStr):
            parts: list = []
            for value in expr.values:
                part = template(value.value if isinstance(value, ast.FormattedValue) else value, function)
                if part is None:
                    return None
                parts.extend(part)
            return tuple(parts)
        return None

    def argument(call: ast.Call, callee: ast.FunctionDef, name: str) -> ast.AST | None:
        for keyword in call.keywords:
            if keyword.arg == name:
                return keyword.value
        positional = [arg.arg for arg in (*callee.args.posonlyargs, *callee.args.args)]
        if isinstance(call.func, ast.Attribute) and positional[:1] == ["self"]:
            positional = positional[1:]
        if name in positional and positional.index(name) < len(call.args):
            return call.args[positional.index(name)]
        every = [*callee.args.posonlyargs, *callee.args.args]
        defaults = {
            arg.arg: default
            for arg, default in zip(every[len(every) - len(callee.args.defaults):], callee.args.defaults)
        }
        defaults.update({
            arg.arg: default
            for arg, default in zip(callee.args.kwonlyargs, callee.args.kw_defaults)
            if default is not None
        })
        return defaults.get(name)

    def callees(call: ast.Call, function: ast.FunctionDef, scopes) -> list[ast.FunctionDef]:
        if isinstance(call.func, ast.Attribute):
            return by_name.get(call.func.attr, [])
        if isinstance(call.func, ast.Name):
            visible = {id(scope) for scope in (*scopes, function)}
            nested = [
                candidate for candidate, parents in functions
                if candidate.name == call.func.id and parents and id(parents[-1]) in visible
            ]
            return nested or [
                candidate for candidate, parents in functions
                if candidate.name == call.func.id and not parents
            ]
        return []

    templates: dict[int, set[tuple]] = {}
    codes: set[str] = set()
    unresolved: list[str] = []

    def add(function: ast.FunctionDef, parts: tuple, lineno: int) -> bool:
        if all(isinstance(part, str) for part in parts):
            codes.add("".join(parts))
            return False
        if (function.name in _EMITTERS) or not params(function):
            unresolved.append(f"line {lineno}")
            return False
        known = templates.setdefault(id(function), set())
        if parts in known:
            return False
        known.add(parts)
        return True

    for function, _ in functions:
        if function.name in _EMITTERS:
            continue
        for call in own_calls(function):
            if (
                isinstance(call.func, ast.Attribute)
                and call.func.attr in _EMITTERS
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "self"
                and call.args
            ):
                parts = template(call.args[0], function)
                if parts is None:
                    unresolved.append(f"line {call.lineno}: {ast.unparse(call.args[0])}")
                else:
                    add(function, parts, call.lineno)

    changed = True
    while changed:
        changed = False
        for function, scopes in functions:
            for call in own_calls(function):
                for callee in callees(call, function, scopes):
                    for parts in list(templates.get(id(callee), ())):
                        expanded: list = []
                        for part in parts:
                            if isinstance(part, str):
                                expanded.append(part)
                                continue
                            value = argument(call, callee, part[1])
                            resolved = None if value is None else template(value, function)
                            if resolved is None:
                                unresolved.append(f"line {call.lineno}: {callee.name}({part[1]})")
                                break
                            expanded.extend(resolved)
                        else:
                            changed |= add(function, tuple(expanded), call.lineno)
    return codes, sorted(set(unresolved))


def test_special_finding_code_sets_name_codes_the_audit_emits() -> None:
    codes, unresolved = _audit_finding_codes()
    assert unresolved == []
    assert len(codes) > 300

    never_publishable = surfaces_module.GLOBAL_FINDING_CODES - {
        surfaces_module.LIVE_SAFETY_FINDING_CODE
    }
    assert never_publishable <= codes
    assert surfaces_module.PATH_ROUTED_FINDING_CODES <= codes
    assert audit_module.CROSS_VIEW_CONSISTENCY_CODES <= codes
    assert not surfaces_module.GLOBAL_FINDING_CODES & (
        surfaces_module.PATH_ROUTED_FINDING_CODES | audit_module.CROSS_VIEW_CONSISTENCY_CODES
    )


def test_unknown_and_unowned_findings_are_attributed_by_path_or_to_every_surface() -> None:
    lineage = Finding(
        "error", "private-analytics-lineage", "analytics lost its private lineage",
        "data/vllm/ci/analytics.json",
    )
    owned_shape = Finding("error", "publication-source-shape", "bad shape", AGENT_HEALTH_RELATIVE)
    unowned_shape = Finding("error", "publication-source-shape", "bad shape", "data/vllm/unowned.json")
    unknown = Finding("error", "agent-health-new-check", "unclassified", AGENT_HEALTH_RELATIVE)
    pathless = Finding("error", "agent-health-new-check", "unclassified")

    assert finding_surfaces(owned_shape) == frozenset({"agent_health"})
    assert finding_surfaces(unknown) == frozenset({"agent_health"})
    assert finding_owners(unowned_shape) == finding_owners(pathless) == frozenset()
    assert finding_surfaces(unowned_shape) == finding_surfaces(pathless) == frozenset(SURFACE_SPECS)
    # A never-publishable finding is restored like any other but never accepted.
    assert finding_surfaces(lineage) == frozenset({"ci_analytics"})
    assert surfaces_module.unavailable_finding_surfaces(lineage) == frozenset()
    assert surfaces_module.unavailable_finding_surfaces(pathless) == frozenset()


@pytest.mark.parametrize(
    ("code", "path"),
    [
        ("public-file-budget", AGENT_HEALTH_RELATIVE),
        ("storage-retention-invalid", "data/vllm/ci/ci_health.json"),
        ("dns-health-payload-budget", "data/vllm/ci/dns_failures.json"),
        ("operations-health-payload-budget", "data/vllm/ci/operations_v2.json"),
    ],
    ids=["public-file", "retention", "dns", "operations"],
)
def test_byte_bounds_can_restore_but_never_mark_a_surface_unavailable(code, path) -> None:
    finding = Finding("error", code, "over budget", path)

    assert finding_surfaces(finding)
    assert surfaces_module.unavailable_finding_surfaces(finding) == frozenset()


def _write_unavailable_agent_health(root: Path, *, since: str, payload: bytes) -> Path:
    agent_health = root / AGENT_HEALTH_RELATIVE
    agent_health.parent.mkdir(parents=True, exist_ok=True)
    agent_health.write_bytes(payload)
    state = {
        **_current_state_payload(),
        "mode": "fallback",
        "degraded_surfaces": ["agent_health"],
        "fallback_surfaces": ["agent_health"],
        "degraded_since": {"agent_health": since},
        "fallback_since": {"agent_health": since},
        "restored_paths": {"agent_health": [AGENT_HEALTH_RELATIVE]},
        "restored_manifest": {
            "agent_health": {AGENT_HEALTH_RELATIVE: _manifest_descriptor(payload)}
        },
        "unavailable_surfaces": ["agent_health"],
        "unavailable_since": {"agent_health": since},
        "unavailable_reasons": {
            "agent_health": {
                "reason": "candidate-and-last-known-good-failed",
                "codes": list(INCIDENT_CODES),
            }
        },
    }
    state_path = root / "data/vllm/ci/publication_state.json"
    state_path.write_text(json.dumps(state))
    return state_path


@pytest.fixture
def agent_health_specs(monkeypatch: pytest.MonkeyPatch) -> None:
    specs = {
        "agent_health": SurfaceSpec(required_paths=(AGENT_HEALTH_RELATIVE,)),
        "queue": SurfaceSpec(required_paths=(QUEUE_JOBS_RELATIVE,)),
    }
    for module in (audit_module, surfaces_module):
        monkeypatch.setattr(module, "SURFACE_SPECS", specs)


def _audit_with_incident_findings(root: Path) -> DashboardAudit:
    audit = DashboardAudit(root)
    for code in INCIDENT_CODES:
        audit.error(code, "old attribution contract", "data/vllm/ci/operations_v2.json")
    audit.error("operations-bundle-schema", "bundle schema changed", "data/vllm/ci/operations_v2_manifest.json")
    audit.accept_unavailable_surfaces()
    return audit


def test_audit_accepts_only_findings_owned_by_an_attested_unavailable_surface(
    tmp_path: Path,
    agent_health_specs: None,
) -> None:
    since = "2026-01-01T00:00:00Z"
    _write_unavailable_agent_health(tmp_path, since=since, payload=b'{"contract":"old"}\n')

    audit = _audit_with_incident_findings(tmp_path)

    # Days past the 36-hour silent-fallback bound: unavailability is declared,
    # not silent, so it does not expire into a global stop.
    assert [finding.code for finding in audit.report.errors] == ["operations-bundle-schema"]
    assert sorted(finding.code for finding in audit.report.degradations) == list(INCIDENT_CODES)
    assert audit.unavailable_surfaces() == frozenset({"agent_health"})


def test_audit_keeps_an_undeclared_code_on_an_unavailable_surface_an_error(
    tmp_path: Path,
    agent_health_specs: None,
) -> None:
    _write_unavailable_agent_health(
        tmp_path, since="2026-01-01T00:00:00Z", payload=b'{"contract":"old"}\n'
    )
    audit = DashboardAudit(tmp_path)
    audit.error(
        "operations-agent-health-options", "a new defect", "data/vllm/ci/operations_v2.json"
    )
    audit.error(INCIDENT_CODES[0], "the declared defect", "data/vllm/ci/operations_v2.json")

    audit.accept_unavailable_surfaces()

    assert [finding.code for finding in audit.report.errors] == ["operations-agent-health-options"]
    assert [finding.code for finding in audit.report.degradations] == [INCIDENT_CODES[0]]


@pytest.mark.parametrize("declared", [True, False])
def test_audit_accepts_the_missing_clock_only_of_an_attested_unavailable_source(
    tmp_path: Path,
    agent_health_specs: None,
    declared: bool,
) -> None:
    state_path = _write_unavailable_agent_health(
        tmp_path,
        since=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        payload=b'{"contract":"old"}\n',
    )
    if not declared:
        state = json.loads(state_path.read_text())
        for key in ("unavailable_surfaces", "unavailable_since", "unavailable_reasons"):
            state.pop(key)
        state_path.write_text(json.dumps(state))
    (tmp_path / "data/vllm/ci/operations_v2.json").write_text(json.dumps({
        "schema_version": 2,
        "hardware_scope": "amd_mi_gpu",
        "generated_at": "2026-08-12T12:00:00Z",
        "sources": {
            "agent_health": {
                "timestamp": None,
                "unavailable_reason": "publication_surface_unavailable",
            },
        },
    }))
    audit = DashboardAudit(tmp_path)

    audit.audit_operations_v2()

    missing_clocks = [
        finding.context.get("source")
        for finding in audit.report.errors
        if finding.code == "operations-source-timestamp"
    ]
    assert ("agent_health" in missing_clocks) is not declared
    assert "analytics" in missing_clocks


def test_audit_ignores_an_unavailable_declaration_without_a_valid_restore_proof(
    tmp_path: Path,
    agent_health_specs: None,
) -> None:
    _write_unavailable_agent_health(
        tmp_path,
        since=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        payload=b'{"contract":"old"}\n',
    )
    (tmp_path / AGENT_HEALTH_RELATIVE).write_text('{"contract":"tampered"}\n')

    audit = _audit_with_incident_findings(tmp_path)

    codes = [finding.code for finding in audit.report.errors]
    assert "publication-fallback-manifest-mismatch" in codes
    assert set(INCIDENT_CODES) <= set(codes)
    assert audit.unavailable_surfaces() == frozenset()


def test_audit_rejects_an_unavailable_surface_outside_the_fallback_lane(
    tmp_path: Path,
    agent_health_specs: None,
) -> None:
    state_path = _write_unavailable_agent_health(
        tmp_path,
        since=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        payload=b'{"contract":"old"}\n',
    )
    state = json.loads(state_path.read_text())
    state["unavailable_surfaces"] = ["queue"]
    state["unavailable_since"] = {"queue": state["fallback_since"]["agent_health"]}
    state["unavailable_reasons"] = {"queue": state["unavailable_reasons"]["agent_health"]}
    state_path.write_text(json.dumps(state))

    audit = _audit_with_incident_findings(tmp_path)

    assert "publication-state-invalid" in [finding.code for finding in audit.report.errors]
    assert audit.unavailable_surfaces() == frozenset()
    assert set(INCIDENT_CODES) <= {finding.code for finding in audit.report.errors}


def test_live_contract_runner_turns_each_failure_into_a_routed_finding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [
        {"nodeid": "tests/vllm/test_a.py::test_schema", "surfaces": ["ci_core"], "kind": "contract"},
        {"nodeid": "tests/vllm/test_a.py::test_counts", "surfaces": ["ci_core"], "kind": "consistency"},
        {"nodeid": "tests/vllm/test_a.py::test_leak", "surfaces": ["dns_health"], "kind": "safety"},
        {"nodeid": "tests/vllm/test_a.py::test_site", "surfaces": [], "kind": "contract"},
    ]

    def fake_pytest(command, **kwargs):
        assert command[1:4] == ["-m", "pytest", "tests/"]
        Path(kwargs["env"]["LIVE_DATA_FAILURES_FILE"]).write_text(
            "".join(json.dumps(record) + "\n" for record in records) + "not json\n"
        )
        return subprocess.CompletedProcess(command, 1, "4 failed", "")

    monkeypatch.setattr(selector_module.subprocess, "run", fake_pytest)
    findings = selector_module.run_live_contracts(tmp_path)

    assert [(f.severity, f.code, sorted(finding_owners(f))) for f in findings] == [
        ("error", "live-data-contract-failure", ["ci_core"]),
        ("degradation", "live-data-contract-failure", ["ci_core"]),
        ("error", "live-data-safety-contract-failure", ["dns_health"]),
        ("error", "live-data-contract-failure", []),
    ]
    assert surfaces_module.unavailable_finding_surfaces(findings[0]) == frozenset()
    assert surfaces_module.unavailable_finding_surfaces(findings[2]) == frozenset()

    # A run that cannot report its failures is one unattributed finding.
    monkeypatch.setattr(
        selector_module.subprocess, "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 2, "", "collection error"),
    )
    [crashed] = selector_module.run_live_contracts(tmp_path)
    assert crashed.code == "live-data-contract-failure"
    assert finding_owners(crashed) == frozenset()


def test_live_data_surface_map_names_existing_tests_and_real_surfaces() -> None:
    import ast

    from tests.vllm import conftest

    def exists(key: str) -> bool:
        filename, *names = key.split("::")
        body = ast.parse((ROOT / "tests/vllm" / filename).read_text()).body
        for name in names:
            node = next(
                (n for n in body if isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name == name),
                None,
            )
            if node is None:
                return False
            body = node.body
        return True

    for key, owners in conftest.LIVE_DATA_TEST_SURFACES.items():
        assert exists(key), key
        assert owners is conftest.BY_PATH or owners <= set(SURFACE_SPECS), key
    for key in conftest.LIVE_DATA_CONSISTENCY_TESTS | conftest.LIVE_DATA_SAFETY_TESTS:
        assert exists(key) and conftest.live_data_test_surfaces(key) is not None, key

    schema = "tests/vllm/test_data_schemas.py::TestCiHealth::test_top_level_keys[amd]"
    assert conftest.live_data_test_surfaces(schema) == {"ci_core"}
    by_path = "tests/vllm/test_data_integrity.py::TestNoConflictMarkers::test_json_is_valid"
    assert conftest.live_data_test_surfaces(f"{by_path}[data/vllm/prs.json]") == {"github_home"}
    assert conftest.live_data_test_surfaces(f"{by_path}[data/site/projects.json]") == frozenset()
    assert conftest.live_data_test_surfaces("tests/vllm/test_x.py::test_new") is None
    assert conftest.live_data_test_kind(
        "tests/vllm/test_data_schemas.py::TestDnsFailures::test_public_payload_has_no_log_or_url_fields"
    ) == "safety"
    assert conftest.live_data_test_kind(
        "tests/vllm/test_org_summary.py::test_published_org_summary_has_consistent_denominators"
    ) == "consistency"
    assert conftest.live_data_test_kind(schema) == "contract"


def test_every_live_data_test_names_the_surfaces_it_reads() -> None:
    """An unmapped live test would fall every surface back; map it instead."""
    from tests.vllm.conftest import live_data_test_surfaces

    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "-m", "live_data", "--collect-only", "-q",
         "-o", "addopts=", "-p", "no:cacheprovider"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    nodes = [line for line in collected if "::" in line]

    assert len(nodes) > 200
    assert [node for node in nodes if live_data_test_surfaces(node) is None] == []
