"""Verify synchronized version declarations across root plugin and eda-agent."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("bump_version", ROOT / "scripts" / "bump_version.py")
bump_version = importlib.util.module_from_spec(SPEC)
assert SPEC is not None and SPEC.loader is not None
SPEC.loader.exec_module(bump_version)


def test_all_release_manifests_share_one_semver():
    ver = bump_version.check_versions(ROOT)
    assert bump_version.SEMVER_RE.fullmatch(ver)
    assert bump_version.check_versions(ROOT, tag=f"v{ver}") == ver
