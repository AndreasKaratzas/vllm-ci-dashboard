#!/usr/bin/env python3
"""Snapshot the all-time visitor total into the published dashboard data.

The header chip reads the live Abacus counter and falls back to this snapshot
when the counter is blocked or down. The snapshot is best effort: any failure
keeps the previous file and exits 0, so publication never depends on Abacus.
Only the read-only ``/get`` endpoint is called; ``/hit`` is left to browsers.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vllm.bounded_json import atomic_write_bytes, pretty_json_bytes  # noqa: E402
from vllm.dashboard_storage_budget import writer_max_bytes  # noqa: E402


ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "view_counter.json"
DEFAULT_OUTPUT = ROOT / "data" / "vllm" / "ci" / "view_count.json"
VIEW_COUNT_MAX_BYTES = writer_max_bytes("view_count")
SAFE_NAME = re.compile(r"[A-Za-z0-9_.-]{3,64}")
TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 4096

Fetcher = Callable[[str], bytes]


def counter_url(config: dict) -> str:
    api = str(config.get("api", "")).rstrip("/")
    namespace = str(config.get("namespace", ""))
    key = str(config.get("key", ""))
    if not api.startswith("https://") or not all(
        SAFE_NAME.fullmatch(part) for part in (namespace, key)
    ):
        raise ValueError("view counter config needs an https api, namespace and key")
    return f"{api}/get/{namespace}/{key}"


def http_get(url: str) -> bytes:
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "vllm-ci-dashboard"}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return response.read(MAX_RESPONSE_BYTES + 1)


def read_visitors(url: str, fetch: Fetcher = http_get) -> int:
    raw = fetch(url)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("counter response is too large")
    value = json.loads(raw).get("value")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"counter returned an invalid value: {value!r}")
    return value


def snapshot(
    output: Path,
    *,
    config_path: Path = CONFIG,
    fetch: Fetcher = http_get,
    now: datetime | None = None,
) -> int | None:
    """Write the current total, or keep the previous snapshot and return None."""
    try:
        visitors = read_visitors(
            counter_url(json.loads(config_path.read_text())), fetch
        )
    except Exception as exc:  # noqa: BLE001 - every failure keeps the last value
        print(f"::warning::visitor count not refreshed: {exc}", file=sys.stderr)
        return None
    generated_at = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = pretty_json_bytes(
        {"schema_version": 1, "generated_at": generated_at, "visitors": visitors}
    )
    if len(payload) > VIEW_COUNT_MAX_BYTES:
        raise RuntimeError("visitor count snapshot exceeds its byte budget")
    atomic_write_bytes(output, payload)
    return visitors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    visitors = snapshot(args.output)
    if visitors is not None:
        print(f"visitor count: {visitors}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
