#!/usr/bin/env python3
"""Render data/site/projects.json from the tracked project configuration."""

from pathlib import Path

import yaml

from vllm.github_home_bundle import publish_projects

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "projects.yaml"
SITE_DATA = ROOT / "data" / "site"


def render_site_data(config):
    """Generate data/site/projects.json for the GitHub Pages dashboard."""
    SITE_DATA.mkdir(parents=True, exist_ok=True)
    out = {"projects": {}}
    for name, cfg in config["projects"].items():
        out["projects"][name] = {
            "repo": cfg["repo"],
            "role": cfg["role"],
        }
        if cfg.get("fork"):
            out["projects"][name]["fork"] = cfg["fork"]
        if "depends_on" in cfg:
            out["projects"][name]["depends_on"] = cfg["depends_on"]
        if "build_workflows" in cfg:
            out["projects"][name]["build_workflows"] = cfg["build_workflows"]
    path = SITE_DATA / "projects.json"
    publish_projects(path, out)
    print(f"Generated {path}")


def main():
    with open(CONFIG) as f:
        config = yaml.safe_load(f)

    render_site_data(config)

    print("Rendering complete.")


if __name__ == "__main__":
    main()
