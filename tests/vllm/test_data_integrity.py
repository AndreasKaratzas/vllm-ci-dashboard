"""
Data integrity tests for the project dashboard.
Validates that CI data files have correct structure and the
vLLM CI view will render correctly.
"""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
DATA = ROOT / "data"
DOCS = ROOT / "docs"


@pytest.mark.live_data
class TestCIHealthData:
    @pytest.fixture
    def health(self):
        path = DATA / "vllm" / "ci" / "ci_health.json"
        if not path.exists():
            pytest.skip("ci_health.json not collected yet")
        return json.loads(path.read_text())

    def test_has_required_top_keys(self, health):
        for key in ["generated_at", "amd", "source_pipeline", "job_scope", "hardware_scope"]:
            assert key in health
        assert health["source_pipeline"] == "ci"
        assert health["job_scope"] == "amd_gpu"
        assert health["hardware_scope"] == "amd_mi_gpu"
        assert not {"upstream", "cuda", "amd-ci"} & health.keys()

    def test_amd_has_latest_build(self, health):
        assert "latest_build" in health.get("amd", {})

    def test_latest_build_has_required_fields(self, health):
        lb = health["amd"]["latest_build"]
        for f in ["build_number", "total_tests", "passed", "failed", "skipped", "pass_rate", "test_groups"]:
            assert f in lb, f"missing: {f}"

    def test_pass_rate_is_valid(self, health):
        assert 0 <= health["amd"]["latest_build"]["pass_rate"] <= 1

    def test_test_counts_consistent(self, health):
        lb = health["amd"]["latest_build"]
        # ``failed`` is the terminal non-passing count and includes pytest
        # errors; ``errors`` is retained as a diagnostic subset.
        assert lb["passed"] + lb["failed"] + lb.get("skipped", 0) <= lb["total_tests"]
        assert lb.get("errors", 0) <= lb["failed"]

    def test_hardware_breakdown_exists(self, health):
        assert len(health["amd"]["latest_build"].get("by_hardware", {})) > 0

    def test_hardware_pass_rates_valid(self, health):
        for hw, d in health["amd"]["latest_build"].get("by_hardware", {}).items():
            if hw == "unknown": continue
            assert 0 <= d["pass_rate"] <= 1, f"{hw} pass_rate={d['pass_rate']}"


@pytest.mark.live_data
class TestAnalyticsData:
    @pytest.fixture
    def analytics(self):
        path = DATA / "vllm" / "ci" / "analytics.json"
        if not path.exists():
            pytest.skip("analytics.json not collected yet")
        return json.loads(path.read_text())

    def test_has_pipelines(self, analytics):
        assert len(analytics) > 0

    def test_pipelines_have_summary(self, analytics):
        for p, d in analytics.items():
            assert "summary" in d, f"{p} missing summary"

    def test_builds_have_jobs(self, analytics):
        for p, d in analytics.items():
            builds = d.get("builds", [])
            if builds:
                assert "jobs" in builds[0], f"{p} build missing jobs"

    def test_ci_analytics_not_blank_when_amd_test_results_exist(self, analytics):
        result_files = list((DATA / "vllm" / "ci" / "test_results").glob("*_amd.jsonl"))
        if not result_files:
            pytest.skip("AMD test-result files not collected yet")
        ci = analytics.get("ci") or {}
        window = (ci.get("windows") or {}).get(ci.get("default_window", "7d"), {})
        assert window.get("builds") or ci.get("builds"), (
            "Current CI analytics must contain build evidence when AMD test results exist"
        )


class TestFrontendFiles:
    def test_index_html_exists(self):
        assert (DOCS / "classic.html").exists()

    def test_index_html_has_sidebar(self):
        html = (DOCS / "classic.html").read_text()
        assert 'id="sidebar"' in html
        assert 'id="main-content"' in html

    def test_all_tabs_present(self):
        """CI tabs can be in HTML or dynamically registered via JS."""
        html = (DOCS / "classic.html").read_text()
        js = (DOCS / "assets" / "js" / "utils.js").read_text()
        for tab in ["ci-health", "ci-analytics", "ci-perf-eval", "ci-omni"]:
            in_html = f'data-tab="{tab}"' in html
            in_js = f"id: '{tab}'" in js
            assert in_html or in_js, f"missing tab: {tab} (not in HTML or registerCISection)"
        assert 'data-tab="projects"' in html, "missing tab: projects"
        assert 'id="parity-view"' in html, (
            "Test parity should render inside Home now that the static Home/Test Parity tabs are merged"
        )



    def test_css_exists(self):
        assert (DOCS / "assets" / "css" / "dashboard.css").exists()

    def test_css_has_sidebar(self):
        css = (DOCS / "assets" / "css" / "dashboard.css").read_text()
        assert "#sidebar" in css
        assert ".overlay-backdrop" in css






    def test_theme_toggle_exists(self):
        """index.html must have a theme toggle button and data-theme attribute."""
        html = (DOCS / "classic.html").read_text()
        assert 'id="theme-toggle"' in html, "missing theme toggle button"
        assert 'data-theme' in html, "missing data-theme attribute for theme switching"

    def test_css_has_light_and_dark_themes(self):
        """dashboard.css must define both light and dark theme variables."""
        css = (DOCS / "assets" / "css" / "dashboard.css").read_text()
        assert '[data-theme="dark"]' in css, "missing dark theme CSS variables"
        assert '[data-theme="light"]' in css, "missing light theme CSS variables"















    @pytest.mark.live_data
    def test_queue_stats_computable_from_builds(self):
        """Queue stats must be recomputable from per-build job data and duration_ranking.

        The time window selector filters builds by date and recomputes queue stats.
        This requires either per-job queue fields (new collector) or a job-name-to-queue
        lookup from duration_ranking.
        """
        path = DATA / "vllm" / "ci" / "analytics.json"
        if not path.exists():
            pytest.skip("analytics.json not collected yet")
        data = json.loads(path.read_text())
        for p, d in data.items():
            dr = d.get("duration_ranking", [])
            builds = d.get("builds", [])
            if not dr or not builds:
                continue
            # Build job-name → queue lookup
            job_queues = {j["name"]: j["queues"] for j in dr if j.get("queues")}
            # Check that a reasonable fraction of per-build jobs can be mapped to queues
            total_jobs = 0
            mapped_jobs = 0
            for b in builds[:5]:  # sample first 5 builds
                for j in b.get("jobs", []):
                    total_jobs += 1
                    if j.get("q") or j["name"] in job_queues:
                        mapped_jobs += 1
            if total_jobs > 0:
                ratio = mapped_jobs / total_jobs
                assert ratio >= 0.5, (
                    f"Pipeline {p}: only {ratio:.0%} of per-build jobs map to queues. "
                    f"Time window filtering requires job-to-queue mapping."
                )







@pytest.mark.live_data
class TestSiteAssembly:
    def test_data_dir_exists(self):
        assert (ROOT / "data").exists()

    def test_projects_json(self):
        p = ROOT / "data" / "site" / "projects.json"
        if not p.exists():
            pytest.skip("not rendered yet")
        assert "projects" in json.loads(p.read_text())


# ═══════════════════════════════════════════════════════════════════════════════
# Git conflict marker and JSON validity checks
# ═══════════════════════════════════════════════════════════════════════════════

CONFLICT_MARKERS = re.compile(r'^(<{7}|={7}|>{7})\s', re.MULTILINE)


@pytest.mark.live_data
class TestNoConflictMarkers:
    """Ensure no data files contain git merge conflict markers.

    Concurrent deploys with keep_files can corrupt files on gh-pages.
    These tests catch it early so it doesn't break the live site.
    """

    @staticmethod
    def _all_data_files():
        """Yield all JSON/JSONL files under data/."""
        for p in DATA.rglob("*.json"):
            yield p
        for p in DATA.rglob("*.jsonl"):
            yield p

    @pytest.mark.parametrize("path", list(DATA.rglob("*.json")), ids=lambda p: str(p.relative_to(ROOT)))
    def test_json_no_conflict_markers(self, path):
        """No JSON file should contain git conflict markers."""
        content = path.read_text()
        matches = CONFLICT_MARKERS.findall(content)
        assert not matches, (
            f"{path.relative_to(ROOT)} contains git conflict markers. "
            f"This usually means concurrent deploys corrupted gh-pages."
        )

    @pytest.mark.parametrize("path", list(DATA.rglob("*.jsonl")), ids=lambda p: str(p.relative_to(ROOT)))
    def test_jsonl_no_conflict_markers(self, path):
        """No JSONL file should contain git conflict markers."""
        content = path.read_text()
        matches = CONFLICT_MARKERS.findall(content)
        assert not matches, (
            f"{path.relative_to(ROOT)} contains git conflict markers."
        )

    @pytest.mark.parametrize("path", list(DATA.rglob("*.json")), ids=lambda p: str(p.relative_to(ROOT)))
    def test_json_is_valid(self, path):
        """Every .json file must be valid JSON."""
        content = path.read_text()
        try:
            json.loads(content)
        except json.JSONDecodeError as e:
            pytest.fail(f"{path.relative_to(ROOT)} is not valid JSON: {e}")

    @pytest.mark.parametrize("path", list(DATA.rglob("*.jsonl")), ids=lambda p: str(p.relative_to(ROOT)))
    def test_jsonl_lines_are_valid(self, path):
        """Every non-empty line in a .jsonl file must be valid JSON."""
        for i, line in enumerate(path.read_text().splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                json.loads(line)
            except json.JSONDecodeError as e:
                pytest.fail(
                    f"{path.relative_to(ROOT)} line {i} is not valid JSON: {e}\n"
                    f"  Content: {line[:200]}"
                )
