"""Static contracts for the public publication-status banner."""

import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
INDEX = (ROOT / "docs" / "classic.html").read_text()
SCRIPT = (ROOT / "docs" / "assets" / "js" / "publication-status.js").read_text()
CSS = (ROOT / "docs" / "assets" / "css" / "dashboard.css").read_text()
MANIFEST = (ROOT / "config" / "public_data_manifest.json").read_text()


def test_publication_status_banner_is_global_accessible_and_cache_busted() -> None:
    banner = 'id="publication-status-banner"'
    assert banner in INDEX
    assert INDEX.index(banner) < INDEX.index('id="tab-projects"')
    assert 'aria-live="polite"' in INDEX
    assert 'aria-atomic="true"' in INDEX
    assert "assets/js/publication-status.js?v=5" in INDEX


def test_publication_status_script_handles_every_nonhealthy_mode() -> None:
    assert "data/vllm/ci/publication_status.json" in SCRIPT
    for mode in ("degraded", "fallback", "mixed", "blocked"):
        assert f"{mode}: Object.freeze" in SCRIPT
    assert "Publication status unavailable" in SCRIPT
    assert "Dashboard snapshot is stale" in SCRIPT
    assert "HEALTHY_MAX_AGE_MS = 3 * 60 * 60 * 1000" in SCRIPT
    assert "FUTURE_SKEW_MS = 5 * 60 * 1000" in SCRIPT
    assert "REFRESH_INTERVAL_MS = 5 * 60 * 1000" in SCRIPT
    assert "no-store" in SCRIPT
    assert "visibilitychange" in SCRIPT
    assert "pageshow" in SCRIPT
    assert "AbortController" in SCRIPT
    assert "request === requestSerial" in SCRIPT
    assert "?v=${Math.floor" in SCRIPT


def test_healthy_publication_older_than_three_hours_renders_stale() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const sandbox = {
  window: {},
  document: {readyState: 'loading', addEventListener: function () {}},
  Date: Date,
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox, {filename: process.argv[1]});
const viewFor = sandbox.window.PublicationStatusBanner.viewFor;
const now = Date.parse('2026-08-20T16:00:00Z');
const healthy = {
  schema_version: 1,
  mode: 'current',
  status: 'healthy',
  generated_at: '2026-08-20T14:00:00Z',
  degraded_since: null,
  publication_blocked: false,
  uses_fallback: false,
  affected_surfaces: [],
  affected_surface_count: 0,
  fallback_surface_count: 0,
  fresh_degraded_surface_count: 0,
};
assert.equal(viewFor(healthy, now), null);
assert.equal(viewFor({
  ...healthy, generated_at: '2026-08-20T12:00:00Z',
}, now).title, 'Dashboard snapshot is stale');
assert.equal(viewFor({
  ...healthy, generated_at: 'not-a-time',
}, now).title, 'Publication status unavailable');
"""
    result = subprocess.run(
        [node, "-e", script, str(ROOT / "docs" / "assets" / "js" / "publication-status.js")],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_old_noncurrent_publication_escalates_to_stale_snapshot() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const sandbox = {
  window: {},
  document: {readyState: 'loading', addEventListener: function () {}},
  Date: Date,
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox, {filename: process.argv[1]});
const viewFor = sandbox.window.PublicationStatusBanner.viewFor;
const now = Date.parse('2026-08-20T16:00:00Z');
for (const mode of ['degraded', 'fallback', 'mixed']) {
  assert.equal(viewFor({
    mode: mode,
    status: 'degraded',
    generated_at: '2026-08-20T12:00:00Z',
  }, now).title, 'Dashboard snapshot is stale');
}
assert.equal(viewFor({
  mode: 'blocked',
  status: 'blocked',
  generated_at: '2026-08-20T12:00:00Z',
}, now).title, 'Latest dashboard refresh blocked');
"""
    result = subprocess.run(
        [
            node,
            "-e",
            script,
            str(ROOT / "docs" / "assets" / "js" / "publication-status.js"),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_old_core_data_outranks_a_fresh_publication_clock() -> None:
    """Queue refreshes restamp generated_at; the banner follows the core data clock."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const sandbox = {
  window: {},
  document: {readyState: 'loading', addEventListener: function () {}},
  Date: Date,
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox, {filename: process.argv[1]});
const banner = sandbox.window.PublicationStatusBanner;
const now = Date.parse('2026-12-05T21:30:00Z');
const healthy = {
  schema_version: 1,
  mode: 'current',
  status: 'healthy',
  generated_at: '2026-12-05T21:23:48Z',
  degraded_since: null,
  publication_blocked: false,
  uses_fallback: false,
  affected_surfaces: [],
  affected_surface_count: 0,
  fallback_surface_count: 0,
  fresh_degraded_surface_count: 0,
  core_data_as_of: '2026-12-05T20:00:00Z',
  core_stale_after: '2026-12-05T23:00:00Z',
  full_collection_failing: false,
  surfaces: {},
};
assert.equal(banner.viewFor(healthy, now), null);
assert.equal(banner.viewFor({
  ...healthy, core_stale_after: '2026-12-05T21:29:00Z',
}, now).title, 'Core CI data is out of date');
const mixed = {
  ...healthy,
  mode: 'mixed',
  status: 'degraded',
  uses_fallback: true,
  affected_surfaces: ['CI core health', 'Docker builds'],
  core_data_as_of: '2026-12-04T16:59:11Z',
  core_stale_after: '2026-12-04T19:59:11Z',
  full_collection_failing: true,
  surfaces: {
    ci_core: {
      label: 'CI core health',
      data_as_of: '2026-12-04T17:05:46Z',
      failing_since: '2026-12-04T23:22:01Z',
      last_known_good: true,
    },
    docker_builds: {
      label: 'Docker builds',
      data_as_of: null,
      failing_since: '2026-12-04T22:32:03Z',
      last_known_good: false,
    },
  },
};
assert.equal(banner.viewFor(mixed, now).title, 'Core CI data is out of date');
const details = banner.statusDetails(mixed).join(' ');
assert.ok(details.includes('Core CI data as of: 2026-12-04T16:59:11Z.'));
assert.ok(details.includes(
  'Older data: CI core health (data as of 2026-12-04T17:05:46Z, failing since 2026-12-04T23:22:01Z).',
));
const recent = banner.viewFor({
  ...mixed, full_collection_failing: false, core_stale_after: '2026-12-05T23:00:00Z',
}, now);
assert.equal(recent.title, 'Some dashboard areas show older or degraded data');
"""
    result = subprocess.run(
        [node, "-e", script, str(ROOT / "docs" / "assets" / "js" / "publication-status.js")],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "recovered" not in SCRIPT


def test_future_or_contradictory_healthy_status_fails_closed() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const sandbox = {
  window: {},
  document: {readyState: 'loading', addEventListener: function () {}},
  Date: Date,
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox, {filename: process.argv[1]});
const banner = sandbox.window.PublicationStatusBanner;
const now = Date.parse('2026-08-20T16:00:00Z');
const healthy = {
  schema_version: 1,
  mode: 'current',
  status: 'healthy',
  generated_at: '2026-08-20T15:30:00Z',
  degraded_since: null,
  publication_blocked: false,
  uses_fallback: false,
  affected_surfaces: [],
  affected_surface_count: 0,
  fallback_surface_count: 0,
  fresh_degraded_surface_count: 0,
};
assert.equal(banner.viewFor({
  ...healthy, generated_at: '2026-08-20T16:06:00Z',
}, now).title, 'Publication status unavailable');
assert.equal(banner.viewFor({
  ...healthy, affected_surface_count: 1,
}, now).title, 'Publication status unavailable');
assert.equal(banner.viewFor({
  ...healthy, generated_at: '2026-08-20T15:30:00',
}, now).title, 'Publication status unavailable');
assert.equal(
  banner.statusUrl(now),
  `data/vllm/ci/publication_status.json?v=${Math.floor(now / 60000)}`,
);
"""
    result = subprocess.run(
        [
            node,
            "-e",
            script,
            str(ROOT / "docs" / "assets" / "js" / "publication-status.js"),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_publication_status_rendering_does_not_inject_remote_content() -> None:
    assert ".textContent = view.title" in SCRIPT
    assert ".textContent = view.message" in SCRIPT
    assert "meta.textContent = details.join" in SCRIPT
    assert "innerHTML" not in SCRIPT


def test_publication_status_banner_has_warning_and_critical_styles() -> None:
    assert ".publication-status-banner" in CSS
    assert ".publication-status-banner[hidden]" in CSS
    assert ".publication-status-banner.is-critical" in CSS
    assert ".publication-status-banner.is-critical .publication-status-icon" in CSS


def test_public_status_is_generated_while_private_state_remains_private() -> None:
    assert '"vllm/ci/publication_state.json"' in MANIFEST
    assert '"vllm/ci/publication_status.json"' in MANIFEST
    assert '"vllm/ci/*_state.json"' in MANIFEST
