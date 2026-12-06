"""Fail-closed contracts for the GitHub Pages publication boundary."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import posixpath
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from vllm import (
    check_git_blob_sizes,
    check_site_health,
    github_git_proof,
    public_projection,
    publication_surfaces,
)
from vllm import publication_limits


ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = ROOT / "config" / "public_data_manifest.json"
BUILD_SCRIPT = ROOT / "scripts" / "build_site.py"
README_PATH = ROOT / "README.md"
VLLM_SCRIPTS_README = ROOT / "scripts" / "vllm" / "README.md"
DASHBOARD_AUDIT = ROOT / "dashboards" / "dashboard-audit.md"
GITIGNORE = ROOT / ".gitignore"
OPERATIONS_MANIFEST_PATH = (
    ROOT / "data" / "vllm" / "ci" / "operations_v2_manifest.json"
)


def _load_build_site_module():
    spec = importlib.util.spec_from_file_location("dashboard_build_site", BUILD_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BUILD_SITE = _load_build_site_module()


def test_operational_documentation_matches_the_canonical_publication_path() -> None:
    readme = README_PATH.read_text()
    scripts_readme = VLLM_SCRIPTS_README.read_text()
    audit = DASHBOARD_AUDIT.read_text()

    for text in (readme,):
        assert "deployed automatically on every push to main" not in text
        assert "scripts/vllm/collect_gating_targets.py" not in text
        assert "scripts/vllm/build_test_group_parity.py" in text
        assert "scripts/vllm/build_operations_snapshot.py" in text
        assert "ticketing" in text and "is tracked outside this repository" in text
        for retired in ("collect_ownership_parity.py", "ci_area_regression_watcher.py",
                        "sync_ci_operations_project.py", "vllm_ci_ownership.json",
                        "PROJECTS_WRITE_TOKEN", "AMD CI Operations"):
            assert retired not in text
        assert "`gating_targets.json` is regenerated" not in text
        assert "The private `operations_v2.json.gz` build input produces bundle v5 with eleven" in text
        assert "Current CI execution metrics use only AMD MI GPU jobs from the `ci` pipeline." in text
        assert "runtime gates" not in text

    assert "vllm_ci_ownership.json" not in scripts_readme
    assert "Every two hours via `hourly-master.yml`" in scripts_readme
    assert "operations_v2_manifest.json + operations_v2/*.json" in scripts_readme
    assert "Contract v9" in scripts_readme
    assert "`ci_analytics` publication surface" in scripts_readme
    assert "`ci-collect.yml` workflow is validation-only" in scripts_readme
    assert "runtime health from the observed `ci` nightly" in audit
    assert "CUDA, NVIDIA, Intel, CPU," in audit
    assert "unknown routing, and legacy `amd-ci` results do not contribute" in audit
    assert "exact evidence links, five-nightly" in audit


def _write(path: Path, text: str = "{}\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _operation_generated_files() -> list[str]:
    return [
        "vllm/ci/org_summary.json",
        "vllm/ci/operations_v2_manifest.json",
        "vllm/ci/queue_history_chart.json",
    ] + [
        f"vllm/ci/operations_v2/{name}.json"
        for name in (
            "amd_agent_health",
            "amd_test_health",
            "comparison",
            "definition_parity",
            "diagnostics",
            "main_ci",
            "nightly",
            "omni",
            "queue",
            "reliability",
            "test_group_parity",
        )
    ]


PUBLICATION_STATE_INPUT = "vllm/ci/publication_state.json"
PUBLICATION_STATUS_OUTPUT = "vllm/ci/publication_status.json"
ANALYTICS_PATH = "vllm/ci/analytics.json"
ANALYTICS_PROJECTOR = "public_analytics_v1"
ANALYTICS_MAX_BYTES = 8 * 1024 * 1024

PRIVATE_ANALYTICS = {
    "ci": {
        "pipeline": "ci",
        "display_name": "AMD MI CI",
        "job_scope": "amd_gpu",
        "hardware_scope": "amd_mi_gpu",
        "days": 30,
        "generated_at": "2026-01-01T00:00:00Z",
        "summary": {"total_builds": 1, "passed": 1, "failed": 0},
        "builds": [{
            "number": 123,
            "state": "passed",
            "created_at": "2026-01-01T00:00:00Z",
            "date": "2026-01-01",
            "passed": 1,
            "failed": 0,
            "soft_failed": 0,
            "total_jobs": 1,
            "author": "private collector identity",
            "jobs": [{
                "name": "Example tests",
                "state": "passed",
                "q": "amd_mi300_1",
                "wait": 1.5,
                "job_id": "private-attempt-id",
            }],
        }],
        "default_window": "30d",
        "windows": {},
        "all_main_reliability": {"private": "full reliability evidence"},
        "main_builds": [{"private": "compatibility reliability rows"}],
        "main_retry_analysis": {"private": "retry evidence"},
    },
}
PRIVATE_ANALYTICS_TEXT = json.dumps(PRIVATE_ANALYTICS, indent=2) + "\n"


def _fixture_manifest() -> dict:
    return {
        "schema_version": 2,
        "policy": "test fixture",
        "required_files": [
            "public.json",
        ],
        "optional_files": ["optional.json"],
        "build_inputs": [
            ANALYTICS_PATH,
            "vllm/ci/operations_v2.json",
            PUBLICATION_STATE_INPUT,
        ],
        "projected_files": [{
            "path": ANALYTICS_PATH,
            "projector": ANALYTICS_PROJECTOR,
            "max_bytes": ANALYTICS_MAX_BYTES,
        }],
        "optional_globs": ["public-reports/*/comparison.json"],
        "generated_files": _operation_generated_files() + [
            PUBLICATION_STATUS_OUTPUT,
        ],
        "never_publish_patterns": [
            "*/.cache/*",
            "vllm/ci/agent_health/*",
            "vllm/ci/test_results/*",
            "private-reports/*/results.jsonl",
            "vllm/perf_eval/events.jsonl",
            "vllm/ci/open_*_issues.json",
            "vllm/ci/*_state.json",
            "vllm/ci/retired_*.json",
            "vllm/ci/operations_v2.json",
        ],
    }


def _assemble_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path]:
    docs = tmp_path / "docs"
    data = tmp_path / "data"
    output = tmp_path / "_site"
    manifest_path = tmp_path / "public_data_manifest.json"
    _write(docs / "index.html", "<html>fixture</html>\n")
    _write(data / "public.json", '{"public": true}\n')
    _write(data / "optional.json", '{"optional": true}\n')
    _write(data / ANALYTICS_PATH, PRIVATE_ANALYTICS_TEXT)
    _write(
        data / "vllm/ci/operations_v2.json",
        json.dumps(
            {
                "schema_version": 2,
                "generated_at": "2026-01-01T00:00:00Z",
            }
        ),
    )
    _write(
        data / PUBLICATION_STATE_INPUT,
        json.dumps(
            {
                "mode": "fallback",
                "generated_at": "2026-01-01T01:00:00Z",
                "degraded_since": {"ci": "2026-01-01T00:00:00Z"},
                "degraded_surfaces": ["ci"],
                "fallback_surfaces": ["ci"],
                "candidate_errors": [
                    {
                        "path": "data/private.json",
                        "message": "private diagnostic",
                    }
                ],
                "baseline_ref": "private-ref",
                "restored_manifest": {"ci": {"private/path": {"sha256": "secret"}}},
            }
        ),
    )
    _write(data / "public-reports/example/comparison.json")

    # These represent each sensitive or retired data class that collectors
    # keep locally but the static site must never expose.
    for relative in (
        "vllm/ci/.cache/nightly-rosters-v2/amd/2026-01-01_1.json",
        "vllm/ci/test_results/2026-01-01_amd.jsonl",
        "vllm/ci/agent_health/node_days.jsonl",
        "private-reports/example/results.jsonl",
        "vllm/ci/open_queue_issues.json",
        "vllm/ci/ready_tickets_state.json",
        "vllm/ci/retired_legacy.json",
        "vllm/perf_eval/events.jsonl",
    ):
        _write(data / relative, '{"private": true}\n')

    manifest_path.write_text(json.dumps(_fixture_manifest()))
    monkeypatch.setattr(BUILD_SITE, "DOCS", docs)
    monkeypatch.setattr(BUILD_SITE, "DATA", data)
    monkeypatch.setattr(BUILD_SITE, "PUBLIC_DATA_MANIFEST", manifest_path)
    BUILD_SITE.build_site(output, cache_bust=False)
    return output, data


def test_site_assembly_copies_allowlist_and_generated_sections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output, _ = _assemble_fixture(tmp_path, monkeypatch)

    assert (output / "index.html").read_text() == "<html>fixture</html>\n"
    assert (output / ".nojekyll").exists()
    assert (output / "data/public.json").exists()
    assert (output / "data/optional.json").exists()
    assert (output / "data/public-reports/example/comparison.json").exists()
    projected_path = output / "data" / ANALYTICS_PATH
    projected_text = projected_path.read_text()
    projected_payload = json.loads(projected_text)
    assert projected_payload == BUILD_SITE.project_public_analytics(PRIVATE_ANALYTICS)
    assert projected_text == BUILD_SITE.compact_public_analytics_json(
        PRIVATE_ANALYTICS
    )
    assert projected_text.endswith("\n")
    assert projected_text.count("\n") == 1
    assert "all_main_reliability" not in projected_text
    assert "main_retry_analysis" not in projected_text
    assert "private-attempt-id" not in projected_text
    assert (output / "data/vllm/ci/operations_v2_manifest.json").exists()
    assert not (output / "data/vllm/ci/operations_v2.json").exists()
    assert not (output / "data" / PUBLICATION_STATE_INPUT).exists()
    public_status = json.loads(
        (output / "data" / PUBLICATION_STATUS_OUTPUT).read_text()
    )
    assert public_status == {
        "schema_version": 1,
        "status": "degraded",
        "mode": "fallback",
        "generated_at": "2026-01-01T01:00:00Z",
        "degraded_since": "2026-01-01T00:00:00Z",
        "uses_fallback": True,
        "publication_blocked": False,
        "affected_surfaces": ["CI health"],
        "surface_ids": ["ci"],
        "pending_surface_ids": [],
        "stale_minutes": public_status["stale_minutes"],
        "core_data_as_of": None,
        "core_stale_after": None,
        "full_collection_failing": False,
        "surfaces": {
            "ci": {
                "label": "CI health",
                "data_as_of": None,
                "failing_since": "2026-01-01T00:00:00Z",
                "last_known_good": True,
            }
        },
        "affected_surface_count": 1,
        "fallback_surface_count": 1,
        "fresh_degraded_surface_count": 0,
    }
    assert json.loads(
        (output / "data/vllm/ci/operations_v2_manifest.json").read_text()
    )["monolith"] is None
    for relative in _operation_generated_files():
        assert (output / "data" / relative).exists()


def test_site_assembly_does_not_modify_or_directly_copy_private_analytics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output, data = _assemble_fixture(tmp_path, monkeypatch)

    source = data / ANALYTICS_PATH
    projected = output / "data" / ANALYTICS_PATH
    assert source.read_text() == PRIVATE_ANALYTICS_TEXT
    assert projected.read_bytes() != source.read_bytes()
    assert "private collector identity" in source.read_text()
    assert "private collector identity" not in projected.read_text()


def test_site_assembly_excludes_private_raw_state_and_retired_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output, data = _assemble_fixture(tmp_path, monkeypatch)

    private_sources = {
        path.relative_to(data).as_posix()
        for path in data.rglob("*")
        if path.is_file() and json.loads(path.read_text()).get("private")
    }
    assert private_sources
    for relative in private_sources:
        assert not (output / "data" / relative).exists(), relative
    assert not (output / "data" / PUBLICATION_STATE_INPUT).exists()


def test_site_assembly_enforces_sub_ninety_mb_file_budget(tmp_path: Path) -> None:
    assert BUILD_SITE.SITE_FILE_MAX_BYTES == 85 * 1024 * 1024
    assert BUILD_SITE.SITE_FILE_MAX_BYTES < 90_000_000
    assert BUILD_SITE.SITE_TOTAL_MAX_BYTES == 256 * 1024 * 1024
    assert BUILD_SITE.SITE_MAX_FILES == 10_000
    (tmp_path / "small.json").write_bytes(b"x" * 8)
    BUILD_SITE.validate_site_file_sizes(tmp_path, max_bytes=8)
    (tmp_path / "large.json").write_bytes(b"x" * 9)

    with pytest.raises(RuntimeError, match="large.json"):
        BUILD_SITE.validate_site_file_sizes(tmp_path, max_bytes=8)


def test_every_publication_boundary_uses_the_shared_hard_limits() -> None:
    mib = 1024 * 1024
    assert publication_limits.PUBLICATION_MAX_BLOB_BYTES == 85 * mib
    assert publication_limits.PUBLICATION_MAX_TREE_BYTES == 256 * mib
    assert publication_limits.PUBLICATION_MAX_FILES == 10_000
    assert publication_limits.PREVIEW_MAX_BYTES == 112 * mib
    assert publication_limits.SINGLE_PREVIEW_MAX_BYTES == 112 * mib

    assert (
        BUILD_SITE.SITE_FILE_MAX_BYTES,
        BUILD_SITE.SITE_TOTAL_MAX_BYTES,
        BUILD_SITE.SITE_MAX_FILES,
    ) == (
        publication_limits.PUBLICATION_MAX_BLOB_BYTES,
        publication_limits.PUBLICATION_MAX_TREE_BYTES,
        publication_limits.PUBLICATION_MAX_FILES,
    )
    assert check_git_blob_sizes.DEFAULT_MAX_BYTES == (
        publication_limits.PUBLICATION_MAX_BLOB_BYTES
    )
    assert check_git_blob_sizes.DEFAULT_MAX_TREE_BYTES == (
        publication_limits.PUBLICATION_MAX_TREE_BYTES
    )
    assert (
        public_projection.MAX_BLOB_BYTES,
        public_projection.MAX_TREE_BYTES,
        public_projection.MAX_FILES,
    ) == (
        publication_limits.PUBLICATION_MAX_BLOB_BYTES,
        publication_limits.PUBLICATION_MAX_TREE_BYTES,
        publication_limits.PUBLICATION_MAX_FILES,
    )
    assert (
        check_site_health.PROJECTION_MAX_BLOB_BYTES,
        check_site_health.PROJECTION_MAX_TREE_BYTES,
        check_site_health.PROJECTION_MAX_FILES,
    ) == (
        publication_limits.PUBLICATION_MAX_BLOB_BYTES,
        publication_limits.PUBLICATION_MAX_TREE_BYTES,
        publication_limits.PUBLICATION_MAX_FILES,
    )
    for profile_name in ("pages", "pages-orphan"):
        profile = github_git_proof.PROFILES[profile_name]
        assert profile.max_blob_bytes == publication_limits.PUBLICATION_MAX_BLOB_BYTES
        assert profile.max_tree_bytes == publication_limits.PUBLICATION_MAX_TREE_BYTES
        assert profile.max_files == publication_limits.PUBLICATION_MAX_FILES
    assert github_git_proof.MAX_PREVIEW_BYTES == publication_limits.PREVIEW_MAX_BYTES
    assert (
        github_git_proof.MAX_SINGLE_PREVIEW_BYTES
        == publication_limits.SINGLE_PREVIEW_MAX_BYTES
    )


def test_site_assembly_enforces_aggregate_and_file_count_budgets(
    tmp_path: Path,
) -> None:
    (tmp_path / "one.json").write_bytes(b"x" * 5)
    (tmp_path / "two.json").write_bytes(b"x" * 4)

    with pytest.raises(RuntimeError, match="aggregate publication budget"):
        BUILD_SITE.validate_site_file_sizes(
            tmp_path,
            max_bytes=8,
            max_total_bytes=8,
            max_files=2,
        )

    with pytest.raises(RuntimeError, match=r"2 files \(max 1\)"):
        BUILD_SITE.validate_site_file_sizes(
            tmp_path,
            max_bytes=8,
            max_total_bytes=9,
            max_files=1,
        )


def test_site_shell_copy_rejects_symlinks(tmp_path: Path) -> None:
    source = tmp_path / "docs"
    source.mkdir()
    (source / "index.html").write_text("public")
    private = tmp_path / "private.txt"
    private.write_text("must not be followed")
    (source / "leak.txt").symlink_to(private)

    with pytest.raises(ValueError, match="cannot contain symlinks"):
        BUILD_SITE.copy_tree_contents(source, tmp_path / "site")


@pytest.mark.parametrize(
    ("mode", "expected_status", "uses_fallback", "blocked"),
    [
        ("current", "healthy", False, False),
        ("degraded", "degraded", False, False),
        ("fallback", "degraded", True, False),
        ("mixed", "degraded", True, False),
        ("blocked", "blocked", False, True),
    ],
)
def test_publication_status_projection_supports_every_public_mode(
    mode: str,
    expected_status: str,
    uses_fallback: bool,
    blocked: bool,
) -> None:
    payload = BUILD_SITE.project_publication_status({
        "mode": mode,
        "generated_at": "2026-01-01T00:00:00Z",
    })

    assert payload["status"] == expected_status
    assert payload["uses_fallback"] is uses_fallback
    assert payload["publication_blocked"] is blocked


def test_publication_status_projection_never_exposes_private_diagnostics() -> None:
    payload = BUILD_SITE.project_publication_status({
        "mode": "mixed",
        "generated_at": "2026-01-01T01:00:00Z",
        "degraded_since": {
            "ci": "2026-01-01T00:00:00Z",
            "private/path": "leaked timestamp",
        },
        "degraded_surfaces": ["ci", "queue", "private/path"],
        "fresh_degraded_surfaces": ["queue"],
        "fallback_surfaces": ["ci"],
        "candidate_errors": [{
            "message": "do not publish this secret",
            "path": "data/private.json",
        }],
        "final_errors": [{"message": "another secret"}],
        "baseline_ref": "private-git-ref",
        "restored_manifest": {
            "ci": {"data/private.json": {"sha256": "private-hash"}},
        },
    })

    assert set(payload) == {
        "schema_version",
        "status",
        "mode",
        "generated_at",
        "degraded_since",
        "uses_fallback",
        "publication_blocked",
        "affected_surfaces",
        "surface_ids",
        "pending_surface_ids",
        "stale_minutes",
        "core_data_as_of",
        "core_stale_after",
        "full_collection_failing",
        "surfaces",
        "affected_surface_count",
        "fallback_surface_count",
        "fresh_degraded_surface_count",
    }
    assert payload["affected_surfaces"] == ["CI health", "Queue health"]
    assert payload["surface_ids"] == ["ci", "queue"]
    assert payload["affected_surface_count"] == 2
    assert payload["fallback_surface_count"] == 1
    assert payload["fresh_degraded_surface_count"] == 1
    serialized = json.dumps(payload)
    for private_value in (
        "do not publish this secret",
        "data/private.json",
        "private-git-ref",
        "private-hash",
        "private/path",
    ):
        assert private_value not in serialized


SIX_FALLBACKS = json.loads(
    (ROOT / "tests/vllm/fixtures/publication_state_six_fallbacks.json").read_text()
)


def test_publication_status_dates_the_data_not_the_publication() -> None:
    """The real 2026-12-05 state: queue refreshes kept publishing 28h-old core data."""
    payload = BUILD_SITE.project_publication_status(
        SIX_FALLBACKS["publication_state"],
        sources=SIX_FALLBACKS["sources"],
        surface_times={"docker_builds": "2026-12-04T16:07:10Z", "dns_health": "bad"},
    )

    assert payload["generated_at"] == "2026-12-05T21:23:48Z"
    assert payload["publication_blocked"] is False
    assert payload["core_data_as_of"] == "2026-12-04T16:59:11Z"
    assert payload["core_stale_after"] == "2026-12-04T19:59:11Z"
    assert payload["full_collection_failing"] is True
    assert list(payload["surfaces"]) == payload["surface_ids"]
    assert payload["surfaces"]["ci_core"] == {
        "label": "CI core health",
        # The oldest collector clock; the upstream nightly's own time is not one.
        "data_as_of": "2026-12-04T17:05:46Z",
        "failing_since": "2026-12-04T23:22:01Z",
        "last_known_good": True,
    }
    assert payload["surfaces"]["docker_builds"] == {
        "label": "Docker builds",
        "data_as_of": "2026-12-04T16:07:10Z",
        "failing_since": "2026-12-04T22:32:03Z",
        "last_known_good": False,
    }


@pytest.mark.parametrize(
    ("core_age", "expected"),
    [(timedelta(minutes=170), False), (timedelta(hours=28), True)],
)
def test_healthy_publication_still_reports_a_failing_full_collection(
    core_age: timedelta, expected: bool
) -> None:
    """A full run that never reaches the selector leaves no state; the data clock tells."""
    published = datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc)
    collected = (published - core_age).isoformat().replace("+00:00", "Z")
    payload = BUILD_SITE.project_publication_status(
        {"mode": "current", "generated_at": "2026-12-05T21:00:00Z"},
        sources={
            "ci_health": {"timestamp": collected},
            "queue_timeseries": {"timestamp": "2026-12-05T20:55:00Z"},
            "analytics": {"timestamp": "not a time"},
        },
    )

    assert payload["status"] == "healthy"
    assert payload["core_data_as_of"] == collected
    assert payload["full_collection_failing"] is expected
    assert payload["surfaces"] == {}


@pytest.mark.parametrize("surface", ["ci_core", "queue_workload"])
def test_core_surface_on_last_known_good_inside_the_limit_is_not_a_failing_collection(
    surface: str,
) -> None:
    """One failed candidate with 40-minute-old core data is a warning, not an outage."""
    published = "2026-12-06T02:00:00Z"
    payload = BUILD_SITE.project_publication_status(
        {
            "mode": "fallback",
            "generated_at": published,
            "degraded_surfaces": [surface],
            "fallback_surfaces": [surface],
            "degraded_since": {surface: published},
            "fallback_since": {surface: published},
        },
        sources={"ci_health": {"timestamp": "2026-12-06T01:20:00Z"}},
    )

    assert payload["surfaces"][surface]["last_known_good"] is True
    assert payload["core_stale_after"] == "2026-12-06T04:20:00Z"
    assert payload["full_collection_failing"] is False


def test_publication_status_reads_data_times_from_the_assembled_site(tmp_path: Path) -> None:
    source, site = tmp_path / "data", tmp_path / "site"
    _write(
        source / PUBLICATION_STATE_INPUT,
        json.dumps({
            "mode": "fallback",
            "generated_at": "2026-12-05T21:00:00Z",
            "degraded_surfaces": ["ci_core", "queue_lifecycle"],
            "fallback_surfaces": ["ci_core", "queue_lifecycle"],
            "degraded_since": {"ci_core": "2026-12-04T23:00:00Z"},
        }),
    )
    _write(
        source / "vllm/ci/queue_lifecycle.json",
        json.dumps({"generated_at": "2026-12-04T20:00:00Z"}),
    )
    _write(source / "vllm/ci/dns_failures.json", "not json")
    _write(
        site / "vllm/ci/operations_v2_manifest.json",
        json.dumps({"shell": {"sources": {"ci_health": {"timestamp": "2026-12-04T17:00:00Z"}}}}),
    )

    BUILD_SITE.materialize_publication_status(source, site, {
        "build_inputs": [PUBLICATION_STATE_INPUT],
        "generated_files": [PUBLICATION_STATUS_OUTPUT],
    })

    payload = json.loads((site / PUBLICATION_STATUS_OUTPUT).read_text())
    assert payload["core_data_as_of"] == "2026-12-04T17:00:00Z"
    assert payload["surfaces"]["ci_core"]["data_as_of"] == "2026-12-04T17:00:00Z"
    assert payload["surfaces"]["queue_lifecycle"] == {
        "label": "Queue lifecycle",
        "data_as_of": "2026-12-04T20:00:00Z",
        "failing_since": None,
        "last_known_good": True,
    }


def test_publication_status_projection_names_unavailable_surfaces_only_when_present() -> None:
    current = BUILD_SITE.project_publication_status({
        "mode": "fallback",
        "generated_at": "2026-01-01T01:00:00Z",
        "degraded_surfaces": ["agent_health"],
        "fallback_surfaces": ["agent_health"],
    })
    unavailable = BUILD_SITE.project_publication_status({
        "mode": "mixed",
        "generated_at": "2026-01-01T01:00:00Z",
        "degraded_surfaces": ["agent_health", "queue"],
        "fresh_degraded_surfaces": ["queue"],
        "fallback_surfaces": ["agent_health"],
        "unavailable_surfaces": ["agent_health", "queue", "private/path"],
        "unavailable_reasons": {"agent_health": {"codes": ["private detail"]}},
    })

    assert "unavailable_surfaces" not in current
    assert unavailable["unavailable_surfaces"] == ["Agent health"]
    assert unavailable["unavailable_surface_count"] == 1
    assert "private" not in json.dumps(unavailable)


def test_publication_status_projection_reports_a_pending_surface_as_healthy() -> None:
    pending = BUILD_SITE.project_publication_status({
        "mode": "current",
        "generated_at": "2026-01-01T00:00:00Z",
        "degraded_surfaces": [],
        "pending_surfaces": ["docker_builds", "private/path"],
    })
    degraded = BUILD_SITE.project_publication_status({
        "mode": "degraded",
        "generated_at": "2026-01-01T00:00:00Z",
        "degraded_surfaces": ["docker_builds"],
        "fresh_degraded_surfaces": ["docker_builds"],
        "pending_surfaces": ["docker_builds"],
    })

    assert pending["status"] == "healthy"
    assert pending["affected_surfaces"] == pending["surface_ids"] == []
    assert pending["pending_surface_ids"] == ["docker_builds"]
    assert degraded["status"] == "degraded"
    assert degraded["affected_surfaces"] == ["Docker builds"]
    assert degraded["surface_ids"] == ["docker_builds"]
    assert degraded["pending_surface_ids"] == []


def test_publication_status_projection_publishes_each_surface_stale_limit() -> None:
    payload = BUILD_SITE.project_publication_status({
        "mode": "current",
        "generated_at": "2026-01-01T00:00:00Z",
    })

    targets = json.loads((ROOT / "config/data_freshness_targets.json").read_text())
    assert payload["stale_minutes"]["ci_analytics"] == targets["core"]["stale_minutes"]
    assert payload["stale_minutes"]["queue"] == targets["queue"]["stale_minutes"]
    assert payload["stale_minutes"]["agent_health"] == (
        targets["default_collector_limit_minutes"]
    )
    assert payload["stale_minutes"]["perf_eval"] == (
        targets["sources"]["perf_eval"]["stale_minutes"]
    )


def test_publication_status_projection_rejects_an_unknown_mode() -> None:
    with pytest.raises(ValueError, match="Unsupported publication mode"):
        BUILD_SITE.project_publication_status({"mode": "secret/path"})


def test_publication_status_projection_canonicalizes_safe_timestamps() -> None:
    payload = BUILD_SITE.project_publication_status({
        "mode": "degraded",
        "generated_at": "2026-01-01T01:00:00+01:00",
        "degraded_since": {
            "ci": "not-a-timestamp/data/private.json",
        },
        "degraded_surfaces": ["ci"],
    })

    assert payload["generated_at"] == "2026-01-01T00:00:00Z"
    assert payload["degraded_since"] is None


def test_publication_status_projection_labels_split_and_legacy_ci_surfaces() -> None:
    payload = BUILD_SITE.project_publication_status({
        "mode": "degraded",
        "generated_at": "2026-01-01T00:00:00Z",
        "degraded_surfaces": [
            "ci",
            "ci_analytics",
            "ci_core",
            "ci_gating",
            "ci_changes",
            "ci_hotness",
        ],
    })

    assert payload["affected_surfaces"] == [
        "CI analytics",
        "CI core health",
        "CI health",
    ]


def test_publication_status_projection_labels_split_queue_surfaces() -> None:
    payload = BUILD_SITE.project_publication_status({
        "mode": "degraded",
        "generated_at": "2026-01-01T00:00:00Z",
        "degraded_surfaces": [
            "queue",
            "queue_capacity",
            "queue_workload",
            "queue_omni",
            "queue_lifecycle",
        ],
    })

    assert payload["affected_surfaces"] == [
        "Omni queue surge",
        "Queue capacity",
        "Queue health",
        "Queue lifecycle",
        "Queue workload mapping",
    ]


def test_docs_cannot_smuggle_an_unlisted_data_file_into_site(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = tmp_path / "docs"
    data = tmp_path / "data"
    manifest_path = tmp_path / "public_data_manifest.json"
    _write(docs / "index.html", "<html></html>")
    _write(docs / "data/unlisted.json")
    _write(data / "public.json")
    _write(data / ANALYTICS_PATH, PRIVATE_ANALYTICS_TEXT)
    _write(
        data / "vllm/ci/operations_v2.json",
        '{"schema_version":2,"generated_at":"2026-01-01T00:00:00Z"}',
    )
    _write(
        data / PUBLICATION_STATE_INPUT,
        '{"mode":"current","generated_at":"2026-01-01T00:00:00Z"}',
    )
    manifest_path.write_text(json.dumps(_fixture_manifest()))
    monkeypatch.setattr(BUILD_SITE, "DOCS", docs)
    monkeypatch.setattr(BUILD_SITE, "DATA", data)
    monkeypatch.setattr(BUILD_SITE, "PUBLIC_DATA_MANIFEST", manifest_path)

    with pytest.raises(RuntimeError, match="non-public data files.*unlisted.json"):
        BUILD_SITE.build_site(tmp_path / "_site", cache_bust=False)


def test_missing_required_public_file_fails_closed(tmp_path: Path) -> None:
    manifest = _fixture_manifest()
    with pytest.raises(FileNotFoundError, match="Required public data files"):
        BUILD_SITE.copy_public_data(tmp_path / "data", tmp_path / "site", manifest)


@pytest.mark.parametrize(
    "missing",
    ["vllm/ci/ci_health.json", "vllm/ci/dns_failures.json", "vllm/ci/docker_builds.json"],
)
def test_retirement_preview_compatibility_keeps_current_sources_required(
    tmp_path: Path, missing: str,
) -> None:
    manifest = BUILD_SITE.load_public_data_manifest(MANIFEST_PATH)
    data = tmp_path / "data"
    for relative in manifest["required_files"]:
        if relative != missing:
            _write(data / relative)
    with pytest.raises(FileNotFoundError, match=re.escape(missing)):
        BUILD_SITE.copy_public_data(data, tmp_path / "site", manifest)


def _load_fixture_manifest(tmp_path: Path, payload: dict) -> dict:
    path = tmp_path / "public_data_manifest.json"
    path.write_text(json.dumps(payload))
    return BUILD_SITE.load_public_data_manifest(path)


def test_projected_file_manifest_contract_is_normalized(tmp_path: Path) -> None:
    manifest = _load_fixture_manifest(tmp_path, _fixture_manifest())

    assert manifest["schema_version"] == 2
    assert manifest["projected_files"] == [{
        "path": ANALYTICS_PATH,
        "projector": ANALYTICS_PROJECTOR,
        "max_bytes": ANALYTICS_MAX_BYTES,
    }]
    assert ANALYTICS_PATH in manifest["build_inputs"]
    assert ANALYTICS_PATH not in manifest["required_files"]
    assert ANALYTICS_PATH not in manifest["generated_files"]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda manifest: manifest.update(schema_version=1),
            "Unsupported public data manifest schema",
        ),
        (
            lambda manifest: manifest.update(projected_files={}),
            "projected_files must be a list",
        ),
        (
            lambda manifest: manifest.update(projected_files=["analytics.json"]),
            r"projected_files\[0\] must be an object",
        ),
        (
            lambda manifest: manifest["projected_files"][0].update(extra=True),
            "must contain exactly",
        ),
        (
            lambda manifest: manifest["projected_files"][0].update(
                path="../analytics.json"
            ),
            "must stay below data",
        ),
        (
            lambda manifest: manifest["projected_files"][0].update(
                projector="unknown"
            ),
            "unknown projector",
        ),
        (
            lambda manifest: manifest["projected_files"][0].update(max_bytes=0),
            "max_bytes must be a positive integer",
        ),
        (
            lambda manifest: manifest["projected_files"][0].update(max_bytes=True),
            "max_bytes must be a positive integer",
        ),
        (
            lambda manifest: manifest["projected_files"].append(
                dict(manifest["projected_files"][0])
            ),
            "duplicate paths",
        ),
        (
            lambda manifest: manifest["build_inputs"].remove(ANALYTICS_PATH),
            "must be declared as build inputs",
        ),
        (
            lambda manifest: manifest["required_files"].append(ANALYTICS_PATH),
            "cannot also be public outputs",
        ),
        (
            lambda manifest: manifest["optional_globs"].append(
                "vllm/ci/*.json"
            ),
            "cannot also match direct public globs",
        ),
        (
            lambda manifest: manifest["never_publish_patterns"].append(
                ANALYTICS_PATH
            ),
            "allowlists blocked paths",
        ),
    ],
)
def test_malformed_projected_file_manifest_fails_closed(
    tmp_path: Path,
    mutate,
    message: str,
) -> None:
    manifest = _fixture_manifest()
    mutate(manifest)

    with pytest.raises(ValueError, match=message):
        _load_fixture_manifest(tmp_path, manifest)


def test_projected_file_size_limit_fails_closed(tmp_path: Path) -> None:
    manifest_payload = _fixture_manifest()
    manifest_payload["projected_files"][0]["max_bytes"] = 1
    manifest = _load_fixture_manifest(tmp_path, manifest_payload)
    source_data = tmp_path / "data"
    site_data = tmp_path / "site"
    _write(source_data / ANALYTICS_PATH, PRIVATE_ANALYTICS_TEXT)

    with pytest.raises(RuntimeError, match="Projected public file.*limit is 1"):
        BUILD_SITE.materialize_projected_files(source_data, site_data, manifest)

    assert not (site_data / ANALYTICS_PATH).exists()


def test_validation_requires_declared_projected_outputs(tmp_path: Path) -> None:
    manifest = _load_fixture_manifest(tmp_path, _fixture_manifest())

    with pytest.raises(RuntimeError, match="materialize.*analytics.json"):
        BUILD_SITE.validate_public_data(tmp_path / "site", set(), manifest)


def test_production_manifest_matches_active_assets_and_operation_sections() -> None:
    manifest = BUILD_SITE.load_public_data_manifest(MANIFEST_PATH)
    required = set(manifest["required_files"])
    projected = {descriptor["path"] for descriptor in manifest["projected_files"]}
    allowed_exact = required | set(manifest["optional_files"]) | projected

    assert {
        "site/projects.json",
        "vllm/ci/amd_test_matrix.json",
        "vllm/ci/dns_failures.json",
        "vllm/ci/docker_builds.json",
        "vllm/ci/omni_surge_heuristic.json",
        "vllm/ci/queue_lifecycle.json",
        "vllm/ci/queue_timeseries.jsonl",
        "vllm/ci/workload_mapping.json",
        "vllm/perf_eval/perf_eval.json",
        "vllm/prs.json",
    } <= allowed_exact
    assert manifest["build_inputs"] == [
        ANALYTICS_PATH,
        "vllm/ci/operations_v2.json.gz",
        PUBLICATION_STATE_INPUT,
    ]
    assert "data/vllm/ci/operations_v2.json.gz" in GITIGNORE.read_text().splitlines()
    assert manifest["projected_files"] == [{
        "path": ANALYTICS_PATH,
        "projector": ANALYTICS_PROJECTOR,
        "max_bytes": ANALYTICS_MAX_BYTES,
    }]
    assert ANALYTICS_PATH not in required
    assert ANALYTICS_PATH not in manifest["generated_files"]
    assert PUBLICATION_STATUS_OUTPUT in manifest["generated_files"]
    assert "vllm/ci/org_summary.json" in manifest["generated_files"]
    assert (
        "vllm/ci/operations_v2/comparison_retry_evidence.json"
        not in manifest["generated_files"]
    )

    forbidden = {
        "users.json",
        "vllm/ci/engineers.enc.json",
        "vllm/ci/kill_auth.enc.json",
        "vllm/ci/gating_proposals.json",
        "vllm/ci/ready_tickets.json",
        "vllm/ci/.cache/nightly-rosters-v2/amd/2026-01-01_1.json",
        "vllm/ci/agent_health/node_days.jsonl",
        "vllm/ci/dns_health/scan_state.json.gz",
        "vllm/ci/dns_health/scan_state.fernet",
        "vllm/ci/open_queue_issues.json",
        "vllm/ci/ready_tickets_state.json",
        "vllm/ci/operations_v2.json",
        "vllm/ci/operations_v2.json.gz",
        PUBLICATION_STATE_INPUT,
        "vllm/ci/test_results/2026-07-27_amd.jsonl",
        "vllm/ci/test_builds/index.json",
        "vllm/ci/test_builds/example/comparison.json",
        "vllm/ci/test_builds/example/results.jsonl",
        "vllm/perf_eval/events.jsonl",
        "vllm/ci/queue_lifecycle_jobs/2026-08-11.jsonl.gz",
    }
    for relative in forbidden:
        assert relative not in allowed_exact
        assert not any(
            fnmatch.fnmatchcase(relative, pattern)
            for pattern in manifest["optional_globs"]
        )
        assert any(
            fnmatch.fnmatchcase(relative, pattern)
            for pattern in manifest["never_publish_patterns"]
        )
    assert any(
        fnmatch.fnmatchcase("vllm/ci/dns_health/scan_state.json.gz", pattern)
        for pattern in manifest["never_publish_patterns"]
    )
    assert any(
        fnmatch.fnmatchcase("vllm/ci/dns_health/scan_state.fernet", pattern)
        for pattern in manifest["never_publish_patterns"]
    )
    assert "data/vllm/ci/dns_health/" in GITIGNORE.read_text().splitlines()


def test_tracked_operations_manifest_names_only_the_bounded_monolith() -> None:
    manifest = json.loads(OPERATIONS_MANIFEST_PATH.read_text())
    assert manifest["monolith"] == "operations_v2.json.gz"


@pytest.mark.live_data
def test_production_manifest_matches_current_operation_sections() -> None:
    manifest = BUILD_SITE.load_public_data_manifest(MANIFEST_PATH)
    required = set(manifest["required_files"])
    projected = {descriptor["path"] for descriptor in manifest["projected_files"]}
    allowed_exact = required | set(manifest["optional_files"]) | projected

    assert all(
        (ROOT / "data" / relative).is_file()
        for relative in manifest["build_inputs"]
    )
    assert all((ROOT / "data" / relative).is_file() for relative in required)

    operation_manifest = json.loads(
        (ROOT / "data/vllm/ci/operations_v2_manifest.json").read_text()
    )
    operation_sections = {
        f"vllm/ci/{descriptor['path']}"
        for descriptor in operation_manifest["sections"].values()
    }
    operation_outputs = operation_sections | {
        "vllm/ci/org_summary.json",
        "vllm/ci/operations_v2_manifest.json",
        "vllm/ci/queue_history_chart.json",
    }
    assert operation_outputs == (
        set(manifest["generated_files"]) - {PUBLICATION_STATUS_OUTPUT}
    )
    # Source paths are relative to vllm/ci/ and may leave it (../perf_eval/...).
    published_diagnostic_sources = {
        posixpath.normpath(f"vllm/ci/{record['path']}")
        for record in operation_manifest["shell"]["sources"].values()
        if record.get("published") is not False
    }
    private_diagnostic_sources = {
        posixpath.normpath(f"vllm/ci/{record['path']}")
        for record in operation_manifest["shell"]["sources"].values()
        if record.get("published") is False
    }
    retired_ledgers = {
        path.removeprefix("data/") for path in publication_surfaces.RETIRED_TICKETING_PATHS
    }
    assert published_diagnostic_sources <= allowed_exact
    assert private_diagnostic_sources.isdisjoint(allowed_exact)
    assert retired_ledgers.isdisjoint(
        published_diagnostic_sources | private_diagnostic_sources
    )


@pytest.mark.live_data
def test_production_site_materializes_bounded_public_analytics(tmp_path: Path) -> None:
    manifest = BUILD_SITE.load_public_data_manifest(MANIFEST_PATH)
    site_data = tmp_path / "site-data"

    projected = BUILD_SITE.materialize_projected_files(
        ROOT / "data",
        site_data,
        manifest,
    )

    assert projected == {ANALYTICS_PATH}
    output = site_data / ANALYTICS_PATH
    descriptor = manifest["projected_files"][0]
    assert output.is_file()
    assert output.stat().st_size <= descriptor["max_bytes"]
    assert set(json.loads(output.read_text())) == {"ci"}
    assert "all_main_reliability" not in output.read_text()


@pytest.mark.live_data
def test_every_committed_frontend_data_asset_is_publicly_allowlisted() -> None:
    manifest = BUILD_SITE.load_public_data_manifest(MANIFEST_PATH)
    allowed = (
        set(manifest["required_files"])
        | set(manifest["optional_files"])
        | set(manifest["generated_files"])
        | {descriptor["path"] for descriptor in manifest["projected_files"]}
    )
    pattern = re.compile(r"""['"`](data/[^'"`?\s)]+)""")

    for script in (ROOT / "docs/assets/js").glob("*.js"):
        for match in pattern.finditer(script.read_text()):
            url = match.group(1)
            if "${" in url or not (ROOT / url).is_file():
                continue
            relative = url.removeprefix("data/")
            assert relative in allowed or any(
                fnmatch.fnmatchcase(relative, glob)
                for glob in manifest["optional_globs"]
            ), f"{script.name} fetches data/{relative}, but it is not public"


def _pages_steps(workflow_name: str) -> list[dict]:
    payload = yaml.safe_load(
        (ROOT / ".github/workflows" / workflow_name).read_text()
    )
    steps = next(iter(payload["jobs"].values()))["steps"]
    return [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("peaceiris/actions-gh-pages@")
    ]


def test_authoritative_deployments_replace_gh_pages() -> None:
    hourly = next(
        step
        for step in _pages_steps("hourly-master.yml")
        if step.get("name") == "Deploy to GitHub Pages"
    )
    manual = _pages_steps("deploy-pages.yml")[0]
    for step in (hourly, manual):
        assert step["with"]["keep_files"] is False
        assert step["with"]["force_orphan"] is True


def test_only_exact_tree_workflows_publish_the_root_site() -> None:
    root_publishers: set[str] = set()
    scoped_publishers: set[str] = set()
    for path in (ROOT / ".github/workflows").glob("*.yml"):
        for step in _pages_steps(path.name):
            if step.get("with", {}).get("destination_dir"):
                scoped_publishers.add(path.name)
            else:
                root_publishers.add(path.name)

    # Preview publication also composes the already-proven canonical root and
    # every retained preview into one bounded tree. Publishing only a
    # destination_dir would rely on keep_files and could retain stale or
    # oversized content outside the preview being updated.
    assert root_publishers == {
        "deploy-pages.yml",
        "hourly-master.yml",
        "pr-preview.yml",
    }
    assert scoped_publishers == set()


@pytest.mark.parametrize(
    "workflow_name",
    ["ci-collect.yml", "daily-update.yml", "queue-monitor.yml"],
)
def test_partial_collectors_never_publish_from_a_stale_checkout(
    workflow_name: str,
) -> None:
    assert not _pages_steps(workflow_name)
