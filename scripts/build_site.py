#!/usr/bin/env python3
"""Assemble the published static site from the shell in docs/ and JSON in data/."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Callable

from vllm.build_operations_snapshot import (
    load_snapshot_payload,
    write_snapshot_bundle,
)
from vllm.ci.public_analytics import (
    PUBLIC_ANALYTICS_PROJECTOR_ID,
    compact_public_analytics_json,
    project_public_analytics,
)
from vllm.publication_limits import (
    PUBLICATION_MAX_BLOB_BYTES,
    PUBLICATION_MAX_FILES,
    PUBLICATION_MAX_TREE_BYTES,
)
from vllm.data_freshness_targets import (
    core_clock_sources,
    load_freshness_targets,
    source_stale_minutes,
    surface_stale_minutes,
)
from vllm.publication_surfaces import (
    MANIFEST_SOURCE_SURFACES,
    PUBLICATION_SURFACE_LABELS,
)


ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
DATA = ROOT / "data"
PUBLIC_DATA_MANIFEST = ROOT / "config" / "public_data_manifest.json"
CACHE_BUST_RE = re.compile(r"\?v=\d+")
# The root page is the v2 dashboard; classic.html keeps the views v2 has not
# ported yet. Both reference stable asset names with ?v= cache busters.
SHELL_PAGES = ("index.html", "classic.html")
CACHE_BUST_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
PUBLICATION_STATE_INPUT = "vllm/ci/publication_state.json"
PUBLICATION_STATUS_OUTPUT = "vllm/ci/publication_status.json"
OPERATIONS_MANIFEST_INPUT = "vllm/ci/operations_v2_manifest.json"
# Surfaces the Operations manifest does not date, by the file that does.
SURFACE_DATA_FILES = {
    "dns_health": "vllm/ci/dns_failures.json",
    "docker_builds": "vllm/ci/docker_builds.json",
    "perf_eval": "vllm/perf_eval/perf_eval.json",
    "queue_lifecycle": "vllm/ci/queue_lifecycle.json",
}
SITE_FILE_MAX_BYTES = PUBLICATION_MAX_BLOB_BYTES
SITE_TOTAL_MAX_BYTES = PUBLICATION_MAX_TREE_BYTES
SITE_MAX_FILES = PUBLICATION_MAX_FILES
PROJECTOR_SERIALIZERS: dict[str, Callable[[object], str]] = {
    PUBLIC_ANALYTICS_PROJECTOR_ID: compact_public_analytics_json,
}
PUBLICATION_MODES = frozenset({"current", "degraded", "fallback", "mixed", "blocked"})


def copy_tree_contents(src: Path, dest: Path) -> None:
    """Copy a publication tree without following symlinks or special files."""
    if not src.is_dir() or src.is_symlink():
        raise ValueError(f"Site shell source must be a real directory: {src}")
    dest.mkdir(parents=True, exist_ok=True)
    for child in src.iterdir():
        target = dest / child.name
        if child.is_symlink():
            raise ValueError(f"Site shell source cannot contain symlinks: {child}")
        if child.is_dir():
            copy_tree_contents(child, target)
        elif child.is_file():
            shutil.copy2(child, target)
        else:
            raise ValueError(f"Site shell source must be a regular file: {child}")


def cache_bust_index(index_path: Path, stamp: str) -> None:
    if not index_path.exists():
        return
    text = index_path.read_text()
    updated = CACHE_BUST_RE.sub(f"?v={stamp}", text)
    index_path.write_text(updated)


def _safe_manifest_path(value: object, field: str, *, glob: bool = False) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} entries must be non-empty strings")
    if "\\" in value:
        raise ValueError(f"{field} entry must use POSIX separators: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise ValueError(f"{field} entry must stay below data/: {value!r}")
    if not glob and any(char in value for char in "*?["):
        raise ValueError(f"{field} entries cannot contain globs: {value!r}")
    return path.as_posix()


def load_public_data_manifest(path: Path = PUBLIC_DATA_MANIFEST) -> dict:
    payload = json.loads(path.read_text())
    if payload.get("schema_version") != 2:
        raise ValueError(f"Unsupported public data manifest schema in {path}")

    normalized = dict(payload)
    for field in (
        "required_files",
        "optional_files",
        "build_inputs",
        "generated_files",
    ):
        values = payload.get(field)
        if not isinstance(values, list):
            raise ValueError(f"{field} must be a list in {path}")
        normalized[field] = [
            _safe_manifest_path(value, field)
            for value in values
        ]
        if len(normalized[field]) != len(set(normalized[field])):
            raise ValueError(f"{field} contains duplicate paths in {path}")

    for field in ("optional_globs", "never_publish_patterns"):
        values = payload.get(field)
        if not isinstance(values, list):
            raise ValueError(f"{field} must be a list in {path}")
        normalized[field] = [
            _safe_manifest_path(value, field, glob=True)
            for value in values
        ]

    descriptors = payload.get("projected_files")
    if not isinstance(descriptors, list):
        raise ValueError(f"projected_files must be a list in {path}")
    normalized_descriptors = []
    for index, descriptor in enumerate(descriptors):
        field = f"projected_files[{index}]"
        if not isinstance(descriptor, dict):
            raise ValueError(f"{field} must be an object in {path}")
        expected_keys = {"path", "projector", "max_bytes"}
        if set(descriptor) != expected_keys:
            raise ValueError(
                f"{field} must contain exactly {sorted(expected_keys)} in {path}"
            )
        relative = _safe_manifest_path(descriptor.get("path"), f"{field}.path")
        projector = descriptor.get("projector")
        if not isinstance(projector, str) or projector not in PROJECTOR_SERIALIZERS:
            raise ValueError(f"{field} names an unknown projector in {path}: {projector!r}")
        max_bytes = descriptor.get("max_bytes")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError(f"{field}.max_bytes must be a positive integer in {path}")
        normalized_descriptors.append({
            "path": relative,
            "projector": projector,
            "max_bytes": max_bytes,
        })
    projected_paths = [descriptor["path"] for descriptor in normalized_descriptors]
    if len(projected_paths) != len(set(projected_paths)):
        raise ValueError(f"projected_files contains duplicate paths in {path}")
    normalized["projected_files"] = normalized_descriptors

    public_exact_paths = (
        normalized["required_files"]
        + normalized["optional_files"]
        + normalized["generated_files"]
    )
    build_inputs = set(normalized["build_inputs"])
    overlap = build_inputs & set(public_exact_paths)
    if overlap:
        raise ValueError(
            f"Build inputs cannot also be public outputs in {path}: {sorted(overlap)}"
        )
    undeclared_inputs = sorted(set(projected_paths) - build_inputs)
    if undeclared_inputs:
        raise ValueError(
            "Projected files must be declared as build inputs in "
            f"{path}: {undeclared_inputs}"
        )
    projected_direct_overlap = sorted(set(projected_paths) & set(public_exact_paths))
    if projected_direct_overlap:
        raise ValueError(
            "Projected files cannot also be direct public outputs in "
            f"{path}: {projected_direct_overlap}"
        )
    projected_glob_overlap = sorted(
        relative
        for relative in projected_paths
        if any(
            PurePosixPath(relative).match(pattern)
            for pattern in normalized["optional_globs"]
        )
    )
    if projected_glob_overlap:
        raise ValueError(
            "Projected files cannot also match direct public globs in "
            f"{path}: {projected_glob_overlap}"
        )
    blocked = [
        value
        for value in public_exact_paths + projected_paths
        if any(
            PurePosixPath(value).match(pattern)
            for pattern in normalized["never_publish_patterns"]
        )
    ]
    if blocked:
        raise ValueError(f"Public data manifest allowlists blocked paths: {blocked}")
    return normalized


def _copy_public_file(source_root: Path, dest_root: Path, relative: str) -> bool:
    source = source_root / relative
    if not source.exists():
        return False
    if not source.is_file() or source.is_symlink():
        raise ValueError(f"Public data source must be a regular file: {source}")
    try:
        source.resolve().relative_to(source_root.resolve())
    except ValueError as exc:
        raise ValueError(f"Public data source escapes data/: {source}") from exc
    target = dest_root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return True


def copy_public_data(
    source_root: Path,
    dest_root: Path,
    manifest: dict,
) -> set[str]:
    """Copy the explicit public allowlist and return the paths that were copied."""
    copied: set[str] = set()
    missing: list[str] = []
    for relative in manifest["required_files"]:
        if _copy_public_file(source_root, dest_root, relative):
            copied.add(relative)
        else:
            missing.append(relative)
    if missing:
        raise FileNotFoundError(f"Required public data files are missing: {missing}")

    for relative in manifest["optional_files"]:
        if _copy_public_file(source_root, dest_root, relative):
            copied.add(relative)

    for pattern in manifest["optional_globs"]:
        for source in sorted(source_root.glob(pattern)):
            relative = source.relative_to(source_root).as_posix()
            if _copy_public_file(source_root, dest_root, relative):
                copied.add(relative)
    return copied


def materialize_operations_bundle(
    source_data: Path,
    site_data: Path,
    manifest: dict,
) -> None:
    candidates = (
        "vllm/ci/operations_v2.json",
        "vllm/ci/operations_v2.json.gz",
    )
    declared = [
        relative
        for relative in candidates
        if relative in manifest["build_inputs"]
    ]
    if len(declared) != 1:
        raise RuntimeError(
            "Public data manifest must declare exactly one private Operations "
            f"source (.json or .json.gz); found {declared}"
        )
    relative = declared[0]
    source = source_data / relative
    if not source.is_file() or source.is_symlink():
        raise FileNotFoundError(f"Operations build input is missing or unsafe: {source}")
    try:
        source.resolve().relative_to(source_data.resolve())
    except ValueError as exc:
        raise ValueError(f"Operations build input escapes data/: {source}") from exc
    payload = load_snapshot_payload(source)
    output = site_data / relative
    output.parent.mkdir(parents=True, exist_ok=True)
    write_snapshot_bundle(output, payload, write_monolith=False, log=False)


def materialize_projected_files(
    source_data: Path,
    site_data: Path,
    manifest: dict,
) -> set[str]:
    """Project private build inputs into bounded same-path public outputs."""
    projected: set[str] = set()
    for descriptor in manifest["projected_files"]:
        relative = descriptor["path"]
        source = source_data / relative
        if not source.is_file() or source.is_symlink():
            raise FileNotFoundError(
                f"Projected build input is missing or unsafe: {source}"
            )
        try:
            source.resolve().relative_to(source_data.resolve())
        except ValueError as exc:
            raise ValueError(
                f"Projected build input escapes data/: {source}"
            ) from exc

        payload = json.loads(source.read_text())
        encoded = PROJECTOR_SERIALIZERS[descriptor["projector"]](payload).encode()
        if len(encoded) > descriptor["max_bytes"]:
            raise RuntimeError(
                f"Projected public file {relative} is {len(encoded)} bytes; "
                f"limit is {descriptor['max_bytes']} bytes"
            )

        output = site_data / relative
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(encoded)
        projected.add(relative)
    return projected


def _validated_public_timestamp(value: object) -> tuple[str | None, datetime | None]:
    """Return an innocuous, timezone-aware ISO timestamp or no public value."""
    if not isinstance(value, str) or not value or len(value) > 64:
        return None, None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None, None
    if parsed.tzinfo is None:
        return None, None
    canonical = parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return canonical, parsed


def _safe_surface_ids(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return sorted({
        surface
        for surface in value
        if isinstance(surface, str) and surface in PUBLICATION_SURFACE_LABELS
    })


def _safe_surface_labels(value: object) -> list[str]:
    return sorted(PUBLICATION_SURFACE_LABELS[surface] for surface in _safe_surface_ids(value))


def _source_times(sources: object) -> dict[str, tuple[str, datetime]]:
    """Validated collection times of the Operations manifest's sources."""
    times = {}
    for name, record in (sources.items() if isinstance(sources, dict) else ()):
        value, parsed = _validated_public_timestamp(
            record.get("timestamp") if isinstance(record, dict) else None
        )
        if value is not None and parsed is not None:
            times[name] = (value, parsed)
    return times


def _surface_data_times(
    source_times: dict[str, tuple[str, datetime]],
    surface_times: object,
) -> dict[str, str]:
    """Oldest collection time of each surface's data, where one is published."""
    upstream = {
        name
        for name, target in load_freshness_targets()["sources"].items()
        if target.get("kind") == "upstream_activity"
    }
    oldest: dict[str, tuple[str, datetime]] = {}
    for name, stamp in source_times.items():
        surface = MANIFEST_SOURCE_SURFACES.get(name)
        if surface is None or name in upstream:
            continue
        if surface not in oldest or stamp[1] < oldest[surface][1]:
            oldest[surface] = stamp
    result = {surface: stamp[0] for surface, stamp in oldest.items()}
    for surface, value in (
        surface_times.items() if isinstance(surface_times, dict) else ()
    ):
        public_value, _ = _validated_public_timestamp(value)
        if surface in PUBLICATION_SURFACE_LABELS and public_value is not None:
            result.setdefault(surface, public_value)
    return result


def project_publication_status(
    publication_state: object,
    *,
    sources: object = None,
    surface_times: object = None,
) -> dict:
    """Create the small public status projection from private selector state.

    Selector findings, repository refs, restored-file manifests, hashes, and
    paths are intentionally ignored. Only fixed enums, validated timestamps,
    and labels from the local surface allowlist can cross this boundary.

    ``sources`` is the Operations manifest's ``shell.sources`` and
    ``surface_times`` the ``generated_at`` of surfaces it does not list; both
    only date the data and may be absent.
    """
    if not isinstance(publication_state, dict):
        raise ValueError("Publication state must be a JSON object")
    mode = publication_state.get("mode")
    if mode not in PUBLICATION_MODES:
        raise ValueError(f"Unsupported publication mode: {mode!r}")

    affected_ids = sorted(set(
        _safe_surface_ids(publication_state.get("degraded_surfaces"))
        + _safe_surface_ids(publication_state.get("fresh_degraded_surfaces"))
        + _safe_surface_ids(publication_state.get("fallback_surfaces"))
    ))
    affected_labels = _safe_surface_labels(affected_ids)
    pending_ids = sorted(
        set(_safe_surface_ids(publication_state.get("pending_surfaces")))
        - set(affected_ids)
    )
    fallback_labels = _safe_surface_labels(publication_state.get("fallback_surfaces"))
    if mode == "fallback" and not fallback_labels:
        fallback_labels = affected_labels
    fresh_labels = _safe_surface_labels(
        publication_state.get("fresh_degraded_surfaces")
    )
    if mode == "degraded" and not fresh_labels:
        fresh_labels = affected_labels

    generated_at, generated = _validated_public_timestamp(
        publication_state.get("generated_at")
    )
    degraded_candidates: list[tuple[datetime, str]] = []
    failing_since: dict[str, str] = {}
    degraded_since = publication_state.get("degraded_since")
    if isinstance(degraded_since, dict):
        for surface, value in degraded_since.items():
            if surface not in PUBLICATION_SURFACE_LABELS:
                continue
            public_value, parsed = _validated_public_timestamp(value)
            if public_value is not None and parsed is not None:
                degraded_candidates.append((parsed, public_value))
                failing_since[surface] = public_value

    # What the data itself says, whatever the publisher's own clock reads: a
    # queue or DNS refresh restamps generated_at without collecting core data.
    source_times = _source_times(sources)
    data_times = _surface_data_times(source_times, surface_times)
    fallback_ids = set(_safe_surface_ids(publication_state.get("fallback_surfaces")))
    core_times = [
        (name, source_times[name])
        for name in core_clock_sources()
        if name in source_times
    ]
    # The first moment a core source passes its own stale limit.
    core_stale_after = min(
        (
            stamp[1] + timedelta(minutes=source_stale_minutes(name))
            for name, stamp in core_times
        ),
        default=None,
    )
    full_collection_failing = (
        generated is not None
        and core_stale_after is not None
        and generated > core_stale_after
    )

    status = "healthy"
    if mode == "blocked":
        status = "blocked"
    elif mode != "current" or affected_labels:
        status = "degraded"

    # Surfaces whose candidate and last-known-good data both failed: the site
    # shows them as unavailable instead of their data.
    unavailable_labels = [
        label
        for label in _safe_surface_labels(publication_state.get("unavailable_surfaces"))
        if label in fallback_labels
    ]
    return {
        "schema_version": 1,
        "status": status,
        "mode": mode,
        "generated_at": generated_at,
        "degraded_since": (
            min(degraded_candidates, key=lambda item: item[0])[1]
            if degraded_candidates
            else None
        ),
        "uses_fallback": mode in {"fallback", "mixed"},
        "publication_blocked": mode == "blocked",
        "affected_surfaces": affected_labels,
        "surface_ids": affected_ids,
        "pending_surface_ids": pending_ids,
        "stale_minutes": surface_stale_minutes(MANIFEST_SOURCE_SURFACES),
        "core_data_as_of": (
            min(core_times, key=lambda item: item[1][1])[1][0] if core_times else None
        ),
        "core_stale_after": (
            core_stale_after.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            if core_stale_after is not None
            else None
        ),
        "full_collection_failing": full_collection_failing,
        "surfaces": {
            surface: {
                "label": PUBLICATION_SURFACE_LABELS[surface],
                "data_as_of": data_times.get(surface),
                "failing_since": failing_since.get(surface),
                "last_known_good": surface in fallback_ids,
            }
            for surface in affected_ids
        },
        "affected_surface_count": len(affected_labels),
        "fallback_surface_count": len(fallback_labels),
        "fresh_degraded_surface_count": len(fresh_labels),
    } | (
        {
            "unavailable_surfaces": unavailable_labels,
            "unavailable_surface_count": len(unavailable_labels),
        }
        if unavailable_labels
        else {}
    )


def _optional_json(path: Path) -> dict:
    """Read a JSON object that only annotates the status; absent or odd is empty."""
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def materialize_publication_status(
    source_data: Path,
    site_data: Path,
    manifest: dict,
) -> None:
    if PUBLICATION_STATE_INPUT not in manifest["build_inputs"]:
        raise RuntimeError(
            "Publication state is not declared as a build input: "
            f"{PUBLICATION_STATE_INPUT}"
        )
    if PUBLICATION_STATUS_OUTPUT not in manifest["generated_files"]:
        raise RuntimeError(
            "Public publication status is not declared as a generated file: "
            f"{PUBLICATION_STATUS_OUTPUT}"
        )

    source = source_data / PUBLICATION_STATE_INPUT
    if not source.is_file() or source.is_symlink():
        raise FileNotFoundError(
            f"Publication-state build input is missing or unsafe: {source}"
        )
    try:
        source.resolve().relative_to(source_data.resolve())
    except ValueError as exc:
        raise ValueError(
            f"Publication-state build input escapes data/: {source}"
        ) from exc

    shell = _optional_json(site_data / OPERATIONS_MANIFEST_INPUT).get("shell")
    payload = project_publication_status(
        json.loads(source.read_text()),
        sources=shell.get("sources") if isinstance(shell, dict) else None,
        surface_times={
            surface: _optional_json(source_data / relative).get("generated_at")
            for surface, relative in SURFACE_DATA_FILES.items()
        },
    )
    output = site_data / PUBLICATION_STATUS_OUTPUT
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def validate_public_data(
    site_data: Path,
    copied: set[str],
    manifest: dict,
) -> None:
    """Fail closed if assembly emits anything outside the publication contract."""
    generated = set(manifest["generated_files"])
    projected = {
        descriptor["path"]
        for descriptor in manifest["projected_files"]
    }
    published = {
        path.relative_to(site_data).as_posix()
        for path in site_data.rglob("*")
        if path.is_file()
    }
    missing_materialized = sorted((generated | projected) - published)
    if missing_materialized:
        raise RuntimeError(
            "Site assembly did not materialize declared public files: "
            f"{missing_materialized}"
        )

    unexpected = sorted(published - copied - generated - projected)
    if unexpected:
        raise RuntimeError(f"Site assembly emitted non-public data files: {unexpected}")

    blocked = sorted(
        relative
        for relative in published
        if any(
            PurePosixPath(relative).match(pattern)
            for pattern in manifest["never_publish_patterns"]
        )
    )
    if blocked:
        raise RuntimeError(f"Site assembly emitted blocked data files: {blocked}")


def validate_site_file_sizes(
    output_dir: Path,
    *,
    max_bytes: int = SITE_FILE_MAX_BYTES,
    max_total_bytes: int = SITE_TOTAL_MAX_BYTES,
    max_files: int = SITE_MAX_FILES,
) -> None:
    """Reject an oversized or pathological tree before Pages can commit it."""
    if max_bytes <= 0 or max_total_bytes <= 0 or max_files <= 0:
        raise ValueError("site size and file-count limits must be positive")
    files = [
        path
        for path in output_dir.rglob("*")
        if path.is_file() and not path.is_symlink()
    ]
    if len(files) > max_files:
        raise RuntimeError(
            f"Site assembly has {len(files)} files (max {max_files})"
        )
    total_bytes = sum(path.stat().st_size for path in files)
    if total_bytes > max_total_bytes:
        raise RuntimeError(
            "Site assembly exceeds the aggregate publication budget: "
            f"{total_bytes} bytes (max {max_total_bytes})"
        )
    oversized = sorted(
        (
            (path.relative_to(output_dir).as_posix(), path.stat().st_size)
            for path in files
            if path.stat().st_size > max_bytes
        ),
        key=lambda row: (-row[1], row[0]),
    )
    if oversized:
        details = ", ".join(f"{path} ({size} bytes)" for path, size in oversized)
        raise RuntimeError(
            f"Site assembly exceeds the {max_bytes}-byte per-file budget: {details}"
        )


def build_site(
    output_dir: Path,
    cache_bust: bool,
    *,
    cache_bust_value: str | None = None,
) -> None:
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    copy_tree_contents(DOCS, output_dir)
    manifest = load_public_data_manifest(PUBLIC_DATA_MANIFEST)
    copied = copy_public_data(DATA, output_dir / "data", manifest)
    materialize_projected_files(DATA, output_dir / "data", manifest)
    materialize_operations_bundle(DATA, output_dir / "data", manifest)
    materialize_publication_status(DATA, output_dir / "data", manifest)
    validate_public_data(output_dir / "data", copied, manifest)
    (output_dir / ".nojekyll").write_text("")
    if cache_bust:
        stamp = cache_bust_value or str(int(time.time()))
        if CACHE_BUST_VALUE_RE.fullmatch(stamp) is None:
            raise ValueError("cache-bust value must be a safe bounded identifier")
        for page in SHELL_PAGES:
            cache_bust_index(output_dir / page, stamp)
    validate_site_file_sizes(output_dir)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Assemble the GitHub Pages site from docs/ and data/."
    )
    parser.add_argument(
        "--output",
        default="_site",
        help="Output directory relative to repo root (default: _site)",
    )
    parser.add_argument(
        "--cache-bust-index",
        action="store_true",
        help="Rewrite ?v=... asset query strings in the shell pages with the current Unix timestamp.",
    )
    parser.add_argument(
        "--cache-bust-value",
        help=(
            "Use this stable identifier instead of wall-clock time. Canonical and "
            "deploy-only state publications must pass the same generation ID."
        ),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.cache_bust_value is not None and not args.cache_bust_index:
        raise SystemExit("--cache-bust-value requires --cache-bust-index")
    build_site(
        ROOT / args.output,
        cache_bust=args.cache_bust_index,
        cache_bust_value=args.cache_bust_value,
    )


if __name__ == "__main__":
    main()
