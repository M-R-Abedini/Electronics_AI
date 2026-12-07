#!/usr/bin/env python3
"""Check or bump the synchronized Electronics AI release version across manifests.

Keeps ``plugin.json``, ``eda-agent/pyproject.toml``, ``eda-agent/src/eda_agent/__init__.py``,
and ``eda-agent/docs/RELEASE_VERIFICATION.md`` locked to one semantic version.

SPDX-License-Identifier: MIT
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_JSON = ROOT / "plugin.json"
EDA_PYPROJECT = ROOT / "eda-agent" / "pyproject.toml"
EDA_INIT = ROOT / "eda-agent" / "src" / "eda_agent" / "__init__.py"
RELEASE_VERIFICATION = ROOT / "eda-agent" / "docs" / "RELEASE_VERIFICATION.md"

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$")


def read_versions(root: Path = ROOT) -> dict[str, str]:
    plugin_ver = json.loads((root / "plugin.json").read_text(encoding="utf-8"))["version"]

    pyp_text = (root / "eda-agent" / "pyproject.toml").read_text(encoding="utf-8")
    pyp_head = pyp_text.split("\n[tool.", 1)[0]
    m_pyp = re.search(r'^version\s*=\s*"([^"]+)"', pyp_head, re.MULTILINE)
    if not m_pyp:
        raise ValueError("Missing [project] version in eda-agent/pyproject.toml")

    init_text = (root / "eda-agent" / "src" / "eda_agent" / "__init__.py").read_text(encoding="utf-8")
    m_init = re.search(r'^__version__\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
    if not m_init:
        raise ValueError("Missing __version__ in eda-agent/src/eda_agent/__init__.py")

    return {
        "plugin.json": plugin_ver,
        "eda-agent/pyproject.toml": m_pyp.group(1),
        "eda-agent/src/eda_agent/__init__.py": m_init.group(1),
    }


def check_versions(root: Path = ROOT, *, tag: str | None = None) -> str:
    versions = read_versions(root)
    unique = set(versions.values())
    if len(unique) != 1:
        details = ", ".join(f"{k}={v!r}" for k, v in versions.items())
        raise ValueError(f"Version mismatch across manifests: {details}")

    ver = next(iter(unique))
    if not SEMVER_RE.fullmatch(ver):
        raise ValueError(f"Invalid semantic version: {ver!r}")

    rv_path = root / "eda-agent" / "docs" / "RELEASE_VERIFICATION.md"
    if rv_path.is_file():
        rv_text = rv_path.read_text(encoding="utf-8", errors="replace")
        if f"`{ver}`" not in rv_text:
            raise ValueError(
                f"eda-agent/docs/RELEASE_VERIFICATION.md does not reference version `{ver}`"
            )

    if tag is not None:
        normalized_tag = tag.strip().lstrip("vV")
        if normalized_tag != ver:
            raise ValueError(
                f"Git tag {tag!r} does not match declared package version {ver!r}"
            )
    return ver


def set_version(new_version: str, root: Path = ROOT) -> dict[str, str]:
    if not SEMVER_RE.fullmatch(new_version):
        raise ValueError(f"Invalid semantic version: {new_version!r}")

    old = read_versions(root)

    # 1. plugin.json (preserve key ordering & formatting)
    pj_path = root / "plugin.json"
    pj_text = pj_path.read_text(encoding="utf-8")
    pj_updated, count = re.subn(
        r'("version"\s*:\s*)"[^"]+"',
        rf'\g<1>"{new_version}"',
        pj_text,
        count=1,
    )
    if count != 1:
        raise ValueError("Could not update version in plugin.json")
    pj_path.write_text(pj_updated, encoding="utf-8", newline="\n")

    # 2. eda-agent/pyproject.toml
    pyp_path = root / "eda-agent" / "pyproject.toml"
    pyp_text = pyp_path.read_text(encoding="utf-8")
    head, sep, tail = pyp_text.partition("\n[tool.")
    head_updated, count = re.subn(
        r'^(version\s*=\s*)"[^"]+"',
        rf'\g<1>"{new_version}"',
        head,
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError("Could not update [project] version in eda-agent/pyproject.toml")
    pyp_path.write_text(head_updated + sep + tail, encoding="utf-8", newline="\n")

    # 3. eda-agent/src/eda_agent/__init__.py
    init_path = root / "eda-agent" / "src" / "eda_agent" / "__init__.py"
    init_text = init_path.read_text(encoding="utf-8")
    init_updated, count = re.subn(
        r'^(__version__\s*=\s*)"[^"]+"',
        rf'\g<1>"{new_version}"',
        init_text,
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError("Could not update __version__ in eda-agent/src/eda_agent/__init__.py")
    init_path.write_text(init_updated, encoding="utf-8", newline="\n")

    # 4. eda-agent/docs/RELEASE_VERIFICATION.md
    rv_path = root / "eda-agent" / "docs" / "RELEASE_VERIFICATION.md"
    if rv_path.is_file():
        rv_text = rv_path.read_text(encoding="utf-8")
        rv_updated = re.sub(
            r"(Python package `)\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?(`)",
            rf"\g<1>{new_version}\g<2>",
            rv_text,
            count=1,
        )
        rv_updated = re.sub(
            r"(`mcp_server_version` = `)\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?(`)",
            rf"\g<1>{new_version}\g<2>",
            rv_updated,
            count=1,
        )
        rv_path.write_text(rv_updated, encoding="utf-8", newline="\n")

    return {"previous": old["plugin.json"], "current": check_versions(root)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check or bump synchronized Electronics AI versions.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="Verify all version declarations match.")
    group.add_argument("--set", metavar="X.Y.Z", help="Update all version declarations to X.Y.Z.")
    parser.add_argument("--tag", help="With --check, also verify this git tag matches the declared version.")
    args = parser.parse_args(argv)

    try:
        if args.check:
            ver = check_versions(ROOT, tag=args.tag)
            print(json.dumps({"ok": True, "version": ver, "tag": args.tag}))
        else:
            res = set_version(args.set, ROOT)
            print(json.dumps({"ok": True, **res}))
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
