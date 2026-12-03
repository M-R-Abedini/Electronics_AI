# SPDX-License-Identifier: Apache-2.0
"""Pinned upstream integrity verifier, SQLite catalog schema guard, and data-only refresh.

Responsibilities:
1. Verify the vendored ``pcbparts-mcp`` core under ``parts_hub/_upstream/`` matches its
   pinned Commit SHA (``PINNED_UPSTREAM.json``) and contains zero excluded artifacts
   (no ``rules_sources/`` PDFs, no SamacSys ``cse_get_kicad`` / ``cse*.py``).
2. Validate SQLite table and column schemas before opening ``components.db``,
   ``boards.db``, or ``sensor.db``, raising a structured ``SchemaMismatchError`` on drift.
3. Provide ``refresh_data_only(...)`` and a CLI ``--refresh-data-only`` path that updates
   only ``data/catalog/**`` (and optional non-executable JSON/YAML/DB catalog files) with
   zero executable code changes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._upstream import PINNED_UPSTREAM_REPO, PINNED_UPSTREAM_SHA

UPSTREAM_DIR = Path(__file__).resolve().parent / "_upstream"
MANIFEST_PATH = UPSTREAM_DIR / "PINNED_UPSTREAM.json"

FORBIDDEN_PATH_TOKENS = (
    "rules_sources",
    "cse_get_kicad",
    "cse.py",
    "cse_archive.py",
    "cse_store.py",
)

ALLOWED_DATA_EXTENSIONS = frozenset({
    ".json",
    ".jsonl",
    ".tsv",
    ".csv",
    ".yaml",
    ".yml",
    ".db",
    ".sqlite",
    ".gz",
})

BLOCKED_EXECUTABLE_EXTENSIONS = frozenset({
    ".py",
    ".pyc",
    ".pyo",
    ".pyd",
    ".pyw",
    ".sh",
    ".bash",
    ".ps1",
    ".bat",
    ".cmd",
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".pdf",
})

# Required SQLite schema contracts per catalog kind.
REQUIRED_SCHEMAS: dict[str, dict[str, set[str]]] = {
    "components": {
        "components": {
            "lcsc",
            "mpn",
            "manufacturer",
            "package",
            "stock",
            "library_type",
            "subcategory_id",
            "price",
            "description",
            "attributes",
        },
        "subcategories": {"id", "name", "category_id", "category_name"},
        "categories": {"id", "name", "slug"},
        "metadata": {"key", "value"},
        "components_fts": {"lcsc", "mpn", "manufacturer", "description"},
    },
    "boards": {
        "boards": {
            "id",
            "slug",
            "name",
            "layers",
            "component_count",
            "net_count",
            "key_ics_text",
        },
        "board_tags": {"board_id", "tag"},
        "board_key_ics": {"board_id", "ic"},
        "board_components": {
            "id",
            "board_id",
            "ref",
            "value",
            "footprint",
            "mpn",
            "lcsc",
        },
    },
    "sensor": {
        "sensors": {
            "id",
            "name",
            "manufacturer",
            "type",
            "voltage",
            "description",
        },
        "sensor_measures": {"sensor_id", "measure"},
        "sensor_protocols": {"sensor_id", "protocol"},
        "sensor_platforms": {"sensor_id", "platform"},
        "sensor_urls": {"sensor_id", "url"},
        "sensors_fts": {"id", "name", "manufacturer", "description"},
    },
}


class SchemaMismatchError(RuntimeError):
    """Raised when a catalog SQLite DB is missing expected tables or columns."""

    def __init__(
        self,
        kind: str,
        db_path: Path,
        missing_tables: list[str],
        missing_columns: dict[str, list[str]],
    ) -> None:
        self.kind = kind
        self.db_path = Path(db_path)
        self.missing_tables = sorted(missing_tables)
        self.missing_columns = {k: sorted(v) for k, v in sorted(missing_columns.items())}
        parts = [f"Catalog schema mismatch for {kind!r} at {self.db_path}"]
        if self.missing_tables:
            parts.append(f"missing tables: {', '.join(self.missing_tables)}")
        if self.missing_columns:
            cols = "; ".join(f"{t}({', '.join(c)})" for t, c in self.missing_columns.items())
            parts.append(f"missing columns: {cols}")
        super().__init__("; ".join(parts))


class DataRefreshSecurityError(ValueError):
    """Raised when a data-only refresh encounters executable or forbidden files."""


@dataclass(frozen=True)
class PinVerificationResult:
    ok: bool
    repo: str
    commit_sha: str
    verified_files: int
    mismatched_files: list[str] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)
    unexpected_files: list[str] = field(default_factory=list)
    forbidden_hits: list[str] = field(default_factory=list)


def _sha256_file(path: Path) -> str:
    """Compute SHA-256 normalizing CRLF to LF for cross-platform Git checkouts."""
    raw = path.read_bytes()
    if b"\r\n" in raw:
        raw = raw.replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def load_pin_manifest(manifest_path: Path = MANIFEST_PATH) -> dict[str, Any]:
    """Load the pinned upstream manifest JSON."""
    return json.loads(Path(manifest_path).read_text(encoding="utf-8"))


def verify_upstream_pin(
    upstream_dir: Path = UPSTREAM_DIR,
    manifest_path: Path | None = None,
) -> PinVerificationResult:
    """Verify vendored upstream SHA pin, file digests, and absence of excluded content."""
    up = Path(upstream_dir)
    mpath = Path(manifest_path) if manifest_path is not None else up / "PINNED_UPSTREAM.json"
    manifest = load_pin_manifest(mpath)
    commit_sha = str(manifest.get("commit_sha", ""))
    repo = str(manifest.get("repo", ""))
    expected_files: dict[str, str] = dict(manifest.get("files", {}))

    mismatched: list[str] = []
    missing: list[str] = []
    unexpected: list[str] = []
    forbidden: list[str] = []

    if commit_sha != PINNED_UPSTREAM_SHA or repo != PINNED_UPSTREAM_REPO:
        mismatched.append("PINNED_UPSTREAM.json:metadata")

    for rel, expected_sha in sorted(expected_files.items()):
        fp = up / rel
        if not fp.is_file():
            missing.append(rel)
            continue
        if _sha256_file(fp) != expected_sha:
            mismatched.append(rel)

    actual_py = {
        p.relative_to(up).as_posix()
        for p in up.rglob("*.py")
        if p.name != "__init__.py" or p.parent != up
    }
    unexpected = sorted(actual_py - set(expected_files))

    for p in up.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(up).as_posix()
        low = rel.lower()
        if any(tok in low for tok in FORBIDDEN_PATH_TOKENS):
            forbidden.append(rel)
            continue
        if p.suffix == ".py":
            text_low = p.read_text(encoding="utf-8", errors="ignore").lower()
            if "cse_get_kicad" in text_low or "samacsys" in text_low or "rules_sources" in text_low:
                forbidden.append(f"{rel}:forbidden_content")

    ok = not (mismatched or missing or unexpected or forbidden)
    return PinVerificationResult(
        ok=ok,
        repo=repo,
        commit_sha=commit_sha,
        verified_files=len(expected_files) - len(missing) - len(mismatched),
        mismatched_files=mismatched,
        missing_files=missing,
        unexpected_files=unexpected,
        forbidden_hits=forbidden,
    )


def validate_catalog_db(db_path: Path | str, kind: str) -> dict[str, Any]:
    """Validate SQLite schema for ``components``, ``boards``, or ``sensor`` catalog DBs.

    Returns a summary dict with table row counts when valid; raises ``SchemaMismatchError``
    when required tables or columns are missing.
    """
    if kind not in REQUIRED_SCHEMAS:
        raise ValueError(f"Unknown catalog kind {kind!r}; expected one of {sorted(REQUIRED_SCHEMAS)}")
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Catalog database not found: {path}")

    required = REQUIRED_SCHEMAS[kind]
    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
        present_tables = {r[0] for r in rows}

        missing_tables = [t for t in required if t not in present_tables]
        missing_columns: dict[str, list[str]] = {}
        table_columns: dict[str, list[str]] = {}

        for table, req_cols in required.items():
            if table in missing_tables:
                continue
            info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            cols = {row[1] for row in info}
            table_columns[table] = sorted(cols)
            diff = sorted(req_cols - cols)
            if diff:
                missing_columns[table] = diff

        if missing_tables or missing_columns:
            raise SchemaMismatchError(kind, path, missing_tables, missing_columns)

        metadata: dict[str, str] = {}
        if "metadata" in present_tables:
            metadata = dict(conn.execute("SELECT key, value FROM metadata").fetchall())

        primary_table = {"components": "components", "boards": "boards", "sensor": "sensors"}[kind]
        row_count = int(conn.execute(f'SELECT COUNT(*) FROM "{primary_table}"').fetchone()[0])
        return {
            "ok": True,
            "kind": kind,
            "db_path": str(path),
            "row_count": row_count,
            "tables": sorted(required.keys()),
            "columns": table_columns,
            "metadata": metadata,
        }
    finally:
        conn.close()


def open_validated_catalog(db_path: Path | str, kind: str) -> Any:
    """Validate SQLite schema first, then return the corresponding vendored reader instance."""
    path = Path(db_path)
    validate_catalog_db(path, kind)
    if kind == "components":
        from ._upstream.db import ComponentDatabase

        return ComponentDatabase(db_path=path)
    if kind == "boards":
        from ._upstream.boards_db import BoardsDatabase

        return BoardsDatabase(db_path=path)
    if kind == "sensor":
        from ._upstream.sensor_db import SensorDatabase

        return SensorDatabase(db_path=path)
    raise ValueError(f"Unsupported catalog kind: {kind!r}")


def _assert_safe_data_relpath(rel_posix: str) -> None:
    low = rel_posix.lower()
    parts = Path(rel_posix).parts
    if ".." in parts or rel_posix.startswith("/") or ":" in rel_posix:
        raise DataRefreshSecurityError(f"Path traversal rejected in data-only refresh: {rel_posix!r}")
    if any(tok in low for tok in FORBIDDEN_PATH_TOKENS):
        raise DataRefreshSecurityError(f"Forbidden upstream path rejected: {rel_posix!r}")
    suffix = Path(rel_posix).suffix.lower()
    if suffix in BLOCKED_EXECUTABLE_EXTENSIONS:
        raise DataRefreshSecurityError(
            f"Executable/non-data file rejected by --refresh-data-only: {rel_posix!r}"
        )
    if suffix not in ALLOWED_DATA_EXTENSIONS:
        raise DataRefreshSecurityError(
            f"Unsupported extension {suffix!r} in --refresh-data-only: {rel_posix!r}"
        )
    # Enforce strict catalog data scope: only data/catalog/** or catalog/** plus manifest/subcategories
    allowed_prefixes = ("catalog/", "data/catalog/")
    allowed_roots = {
        "manifest.json",
        "subcategories.json",
        "data/manifest.json",
        "data/subcategories.json",
    }
    if not (low.startswith(allowed_prefixes) or low in allowed_roots):
        raise DataRefreshSecurityError(
            f"Path outside data/catalog/** rejected by --refresh-data-only: {rel_posix!r}"
        )


def refresh_data_only(
    source_root: Path | str,
    target_data_dir: Path | str,
    *,
    strict: bool = True,
) -> dict[str, Any]:
    """Copy ONLY ``data/catalog/**`` (plus manifest/subcategories JSON) with zero code changes.

    If ``strict=True`` (default), encountering any executable file (``.py``, ``.ps1``, ``.pdf``,
    etc.) or forbidden path (``rules_sources/``, ``cse*``) inside the staged catalog tree raises
    ``DataRefreshSecurityError`` immediately without writing to ``target_data_dir``.
    """
    src = Path(source_root).resolve()
    dst = Path(target_data_dir).resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"Source directory not found: {src}")

    # Accept either a repo checkout containing data/catalog/ or a direct data/ directory.
    candidates: list[tuple[Path, str]] = []
    base = src / "data" if (src / "data").is_dir() else src

    for item in sorted(base.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(base).as_posix()
        low = rel.lower()
        # Only inspect files under catalog/ or root metadata JSON; when strict, scan catalog/ strictly.
        if low.startswith("catalog/") or low in ("manifest.json", "subcategories.json"):
            try:
                _assert_safe_data_relpath(rel)
            except DataRefreshSecurityError:
                if strict:
                    raise
                continue
            candidates.append((item, rel))
        elif strict and any(tok in low for tok in ("rules_sources", "cse_get_kicad")):
            # Do not touch forbidden trees; ignore outside catalog/ unless someone put them inside catalog/
            continue

    dst.mkdir(parents=True, exist_ok=True)
    copied: dict[str, str] = {}
    for src_file, rel in candidates:
        out_file = dst / rel
        out_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, out_file)
        copied[rel] = _sha256_file(out_file)

    receipt = {
        "refreshed_at": datetime.now(UTC).isoformat(),
        "pinned_upstream_sha": PINNED_UPSTREAM_SHA,
        "executable_code_changed": False,
        "file_count": len(copied),
        "files": copied,
    }
    (dst / "DATA_REFRESH_MANIFEST.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return receipt


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify pinned pcbparts-mcp core, validate SQLite schemas, or refresh data/catalog/** only."
    )
    parser.add_argument("--verify-pin", action="store_true", help="Verify vendored SHA pin & exclusions.")
    parser.add_argument(
        "--validate-db",
        nargs=2,
        metavar=("KIND", "DB_PATH"),
        help="Validate SQLite schema for KIND (components|boards|sensor) at DB_PATH.",
    )
    parser.add_argument(
        "--refresh-data-only",
        nargs=2,
        metavar=("SOURCE_DIR", "TARGET_DATA_DIR"),
        help="Refresh ONLY data/catalog/** files with zero executable code change.",
    )
    args = parser.parse_args(argv)

    if args.verify_pin:
        res = verify_upstream_pin()
        print(json.dumps(res.__dict__, indent=2))
        return 0 if res.ok else 1

    if args.validate_db:
        kind, db_path = args.validate_db
        summary = validate_catalog_db(db_path, kind)
        print(json.dumps(summary, indent=2))
        return 0

    if args.refresh_data_only:
        src_dir, dst_dir = args.refresh_data_only
        receipt = refresh_data_only(src_dir, dst_dir)
        print(json.dumps({k: v for k, v in receipt.items() if k != "files"}, indent=2))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
