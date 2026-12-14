# SPDX-License-Identifier: Apache-2.0
"""One-call deterministic ``/fab-release`` manufacturer packager.

Produces:
  - Deterministic Gerber + Excellon drill archive (fixed ZIP timestamps + sorted order)
  - Corrected JLCPCB/SMT pick-and-place CPL (``cpl_corrected.csv``)
  - Extracted board BOM (``bom.csv``)
  - Assembly drawing PDF (``F.Fab`` / ``Edge.Cuts``) & optional IPC-D-356 netlist
  - Strict DRC/ERC parity + structured ``WAIVERS.md`` ledger
  - Automated ``gerber_compare`` reproducibility check (``scipy.ndimage``, zero diff gate)
  - ``RELEASE_MANIFEST.json`` with SHA-256 digests of every deliverable
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ...libgen.ipc7351 import find_kicad_cli
from ..io.kicad import read_board
from .gerber_compare import GERBER_EXTS, compare_gerber_dirs

# Common JLCPCB SMT library rotation corrections (degrees CCW added mod 360)
DEFAULT_JLCPCB_ROTATION_OFFSETS: dict[str, float] = {
    "SOT-23": 180.0,
    "SOT-23-5": 180.0,
    "SOT-23-6": 180.0,
    "SOIC": 270.0,
    "TSSOP": 270.0,
    "QFN": 270.0,
    "QFP": 270.0,
}


@dataclass(frozen=True)
class ReleaseWaiver:
    """Explicit engineering waiver for a known DRC or ERC rule item."""

    kind: str  # "drc" | "erc"
    rule_type: str
    rationale: str
    approved_by: str = "engineer"


@dataclass
class FabReleaseResult:
    """Structured return payload from ``build_fab_release``."""

    ok: bool
    out_dir: str
    board_path: str
    drc_errors: int
    drc_unwaived_errors: int
    erc_errors: int | None
    erc_unwaived_errors: int | None
    gerber_reproducible: bool
    gerber_compare: dict[str, Any]
    deliverables: dict[str, str] = field(default_factory=dict)
    sha256: dict[str, str] = field(default_factory=dict)
    blocking_reasons: list[str] = field(default_factory=list)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_cli(cli: str, args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [cli, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _count_drc_erc_errors(report_path: Path, waivers: list[ReleaseWaiver], kind: str) -> tuple[int, int, list[dict[str, Any]]]:
    """Return ``(total_errors, unwaived_errors, error_entries)`` from KiCad DRC/ERC JSON."""
    if not report_path.is_file():
        return 0, 0, []
    data = json.loads(report_path.read_text(encoding="utf-8"))
    waived_types = {w.rule_type.strip().lower() for w in waivers if w.kind.lower() == kind}

    violations: list[dict[str, Any]] = []
    if kind == "drc":
        for bucket in ("violations", "unconnected_items", "schematic_parity"):
            for item in data.get(bucket) or []:
                if isinstance(item, dict):
                    sev = str(item.get("severity") or "error").lower()
                    if sev == "error" or bucket == "unconnected_items":
                        violations.append(item)
    else:
        for sheet in data.get("sheets") or []:
            if not isinstance(sheet, dict):
                continue
            for item in sheet.get("violations") or []:
                if isinstance(item, dict) and str(item.get("severity") or "error").lower() == "error":
                    violations.append(item)

    unwaived = [
        v for v in violations if str(v.get("type") or "").strip().lower() not in waived_types
    ]
    return len(violations), len(unwaived), violations


def _write_waivers_md(
    path: Path,
    *,
    board_name: str,
    drc_total: int,
    drc_unwaived: int,
    erc_total: int | None,
    erc_unwaived: int | None,
    waivers: list[ReleaseWaiver],
) -> None:
    lines = [
        f"# Fabrication Release Waivers: `{board_name}`",
        "",
        f"- **Generated (UTC):** `{datetime.now(UTC).isoformat(timespec='seconds')}`",
        f"- **DRC Errors:** `{drc_total}` total (`{drc_unwaived}` unwaived)",
        f"- **ERC Errors:** `{erc_total if erc_total is not None else 'N/A (no schematic)'}` "
        + (f"(`{erc_unwaived}` unwaived)" if erc_unwaived is not None else ""),
        "",
        "## Approved Waivers",
        "",
    ]
    if not waivers:
        lines.append("_No waivers requested or applied (zero-waiver clean release)._")
    else:
        lines.extend([
            "| Domain | Rule Type | Approved By | Engineering Rationale |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for w in waivers:
            lines.append(f"| `{w.kind}` | `{w.rule_type}` | `{w.approved_by}` | {w.rationale} |")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8", newline="\n")


def _generate_corrected_cpl_and_bom(
    board_path: Path,
    pos_csv_path: Path | None,
    cpl_out_path: Path,
    bom_out_path: Path,
    *,
    rotation_offsets: dict[str, float] | None = None,
) -> tuple[int, int]:
    """Produce JLCPCB-ready corrected CPL and consolidated BOM CSV from board + KiCad pos."""
    offsets = DEFAULT_JLCPCB_ROTATION_OFFSETS if rotation_offsets is None else rotation_offsets
    board = read_board(board_path)
    fp_by_ref = {fp.ref: fp for fp in board.footprints}

    def _rot_offset(lib_id: str) -> float:
        up = (lib_id or "").upper()
        for tok, deg in offsets.items():
            if re.search(rf"(?:^|[:_\-]){re.escape(tok.upper())}(?:$|[:_\-\d])", up):
                return float(deg)
        return 0.0

    # 1. Corrected CPL
    cpl_rows: list[list[str]] = []
    if pos_csv_path is not None and pos_csv_path.is_file():
        with pos_csv_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                ref = (row.get("Ref") or row.get("Designator") or "").strip()
                if not ref:
                    continue
                fp = fp_by_ref.get(ref)
                pkg = fp.lib_id if fp else (row.get("Package") or "")
                raw_rot = float(row.get("Rot") or row.get("Rotation") or 0.0)
                corr_rot = (raw_rot + _rot_offset(pkg)) % 360.0
                side_raw = (row.get("Side") or row.get("Layer") or "top").strip().lower()
                layer = "Top" if side_raw.startswith(("t", "f")) else "Bottom"
                cpl_rows.append([
                    ref,
                    f"{float(row.get('PosX') or 0.0):.4f}mm",
                    f"{float(row.get('PosY') or 0.0):.4f}mm",
                    layer,
                    f"{corr_rot:.2f}",
                ])
    else:
        for fp in sorted(board.footprints, key=lambda f: f.ref):
            corr_rot = (fp.rotation + _rot_offset(fp.lib_id)) % 360.0
            cpl_rows.append([
                fp.ref,
                f"{fp.x:.4f}mm",
                f"{fp.y:.4f}mm",
                "Top" if fp.side == "F" else "Bottom",
                f"{corr_rot:.2f}",
            ])

    with cpl_out_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        w.writerows(cpl_rows)

    # 2. Consolidated BOM
    grouped: dict[tuple[str, str], list[str]] = {}
    for fp in sorted(board.footprints, key=lambda f: f.ref):
        grouped.setdefault((fp.value or "", fp.lib_id or ""), []).append(fp.ref)

    with bom_out_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["Designator", "Quantity", "Value", "Footprint"])
        for (val, lib_id), refs in sorted(grouped.items()):
            w.writerow([",".join(refs), str(len(refs)), val, lib_id])

    return len(cpl_rows), len(grouped)


def _pack_deterministic_zip(source_dir: Path, zip_path: Path) -> None:
    """Create a byte-for-byte deterministic ZIP archive (sorted paths + fixed epoch timestamp)."""
    fixed_dt = (2026, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fp in sorted(source_dir.iterdir(), key=lambda p: p.name):
            if not fp.is_file():
                continue
            info = zipfile.ZipInfo(filename=fp.name, date_time=fixed_dt)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, fp.read_bytes())


def build_fab_release(
    board_path: Path | str,
    out_dir: Path | str,
    *,
    schematic_path: Path | str | None = None,
    waivers: list[ReleaseWaiver] | None = None,
    allow_unwaived_drc: bool = False,
    allow_unwaived_erc: bool = False,
    verify_reproducibility: bool = True,
    rotation_offsets: dict[str, float] | None = None,
    kicad_cli: str | None = None,
) -> FabReleaseResult:
    """Build a complete manufacturer-ready fabrication release package with strict DRC/ERC + Gerber diff check."""
    bp = Path(board_path).resolve()
    if not bp.is_file():
        raise FileNotFoundError(f"Board file not found: {bp}")
    cli = kicad_cli or find_kicad_cli()
    if not cli:
        raise RuntimeError("kicad-cli not found; required for deterministic fabrication export.")

    out = Path(out_dir).resolve()
    gerber_dir = out / "gerbers"
    gerber_dir.mkdir(parents=True, exist_ok=True)
    waiver_list = list(waivers or [])
    blocking: list[str] = []

    # 1. Strict DRC check (fail closed if kicad-cli fails or omits report)
    drc_json = out / "drc_report.json"
    if drc_json.exists():
        drc_json.unlink()
    drc_proc = _run_cli(cli, ["pcb", "drc", "--format", "json", "--severity-all", "-o", str(drc_json), str(bp)])
    if drc_proc.returncode != 0 or not drc_json.is_file():
        drc_total = -1
        drc_unwaived = -1
        err_msg = (drc_proc.stderr or drc_proc.stdout or "").strip()
        blocking.append(
            f"DRC check failed to produce a valid report (exit={drc_proc.returncode}"
            + (f": {err_msg[:200]}" if err_msg else "")
            + ")."
        )
    else:
        try:
            drc_total, drc_unwaived, _ = _count_drc_erc_errors(drc_json, waiver_list, "drc")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            drc_total = -1
            drc_unwaived = -1
            blocking.append(f"DRC report could not be parsed: {exc}")
        else:
            if drc_unwaived > 0 and not allow_unwaived_drc:
                blocking.append(f"DRC has {drc_unwaived} unwaived error(s) (total={drc_total}).")

    # 2. Optional strict ERC check (fail closed if schematic was provided but missing/unreadable)
    erc_total: int | None = None
    erc_unwaived: int | None = None
    if schematic_path is not None:
        sp = Path(schematic_path)
        if not sp.is_file():
            erc_total = -1
            erc_unwaived = -1
            blocking.append(f"Schematic file not found for ERC check: {sp}")
        else:
            erc_json = out / "erc_report.json"
            if erc_json.exists():
                erc_json.unlink()
            erc_proc = _run_cli(cli, ["sch", "erc", "--format", "json", "--severity-all", "-o", str(erc_json), str(sp.resolve())])
            if erc_proc.returncode != 0 or not erc_json.is_file():
                erc_total = -1
                erc_unwaived = -1
                err_msg = (erc_proc.stderr or erc_proc.stdout or "").strip()
                blocking.append(
                    f"ERC check failed to produce a valid report (exit={erc_proc.returncode}"
                    + (f": {err_msg[:200]}" if err_msg else "")
                    + ")."
                )
            else:
                try:
                    erc_total, erc_unwaived, _ = _count_drc_erc_errors(erc_json, waiver_list, "erc")
                except (OSError, json.JSONDecodeError, ValueError) as exc:
                    erc_total = -1
                    erc_unwaived = -1
                    blocking.append(f"ERC report could not be parsed: {exc}")
                else:
                    if erc_unwaived > 0 and not allow_unwaived_erc:
                        blocking.append(f"ERC has {erc_unwaived} unwaived error(s) (total={erc_total}).")

    # 3. Export Gerbers + Drill + Position + Assembly PDF + IPC-D-356
    g_res = _run_cli(cli, ["pcb", "export", "gerbers", "-o", str(gerber_dir) + "/", str(bp)])
    if g_res.returncode != 0:
        blocking.append(f"Gerber export failed: {g_res.stderr.strip()}")
    d_res = _run_cli(cli, ["pcb", "export", "drill", "-o", str(gerber_dir) + "/", "--excellon-units", "mm", str(bp)])
    if d_res.returncode != 0:
        blocking.append(f"Drill export failed: {d_res.stderr.strip()}")

    raw_pos = out / "pos_raw.csv"
    _run_cli(cli, ["pcb", "export", "pos", "--format", "csv", "--units", "mm", "-o", str(raw_pos), str(bp)])

    fab_pdf = out / f"{bp.stem}_F_Fab.pdf"
    _run_cli(cli, ["pcb", "export", "pdf", "--layers", "F.Fab,Edge.Cuts", "-o", str(fab_pdf), str(bp)])

    ipc356_path = out / f"{bp.stem}.d356"
    _run_cli(cli, ["pcb", "export", "ipcd356", "-o", str(ipc356_path), str(bp)])

    # 4. Corrected CPL + BOM + WAIVERS.md + Deterministic Gerbers ZIP
    cpl_path = out / "cpl_corrected.csv"
    bom_path = out / "bom.csv"
    _generate_corrected_cpl_and_bom(
        bp,
        raw_pos if raw_pos.is_file() else None,
        cpl_path,
        bom_path,
        rotation_offsets=rotation_offsets,
    )

    waivers_path = out / "WAIVERS.md"
    _write_waivers_md(
        waivers_path,
        board_name=bp.name,
        drc_total=drc_total,
        drc_unwaived=drc_unwaived,
        erc_total=erc_total,
        erc_unwaived=erc_unwaived,
        waivers=waiver_list,
    )

    gerber_zip = out / f"{bp.stem}_gerbers.zip"
    _pack_deterministic_zip(gerber_dir, gerber_zip)

    # 5. Reproducibility verification via scipy.ndimage gerber_compare!
    cmp_report: dict[str, Any] = {"identical": True, "layers_compared": 0, "skipped": True}
    if verify_reproducibility and any(p.suffix.lower() in GERBER_EXTS for p in gerber_dir.iterdir() if p.is_file()):
        with tempfile.TemporaryDirectory(prefix="eai_gerber_repro_") as td:
            repro_dir = Path(td)
            _run_cli(cli, ["pcb", "export", "gerbers", "-o", str(repro_dir) + "/", str(bp)])
            cmp_report = compare_gerber_dirs(gerber_dir, repro_dir)
            if not cmp_report["identical"]:
                blocking.append(
                    f"Gerber reproducibility check failed: max_diff_pixels={cmp_report['max_diff_pixels']}"
                )

    deliverables: dict[str, str] = {}
    sha_map: dict[str, str] = {}
    for key, fpath in (
        ("gerbers_zip", gerber_zip),
        ("cpl_corrected", cpl_path),
        ("bom", bom_path),
        ("fab_pdf", fab_pdf),
        ("ipc_d356", ipc356_path),
        ("waivers_md", waivers_path),
        ("drc_json", drc_json),
    ):
        if fpath.is_file():
            deliverables[key] = str(fpath)
            sha_map[key] = _sha256(fpath)

    manifest = {
        "board_path": str(bp),
        "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "ok": len(blocking) == 0,
        "drc_errors": drc_total,
        "drc_unwaived_errors": drc_unwaived,
        "erc_errors": erc_total,
        "erc_unwaived_errors": erc_unwaived,
        "gerber_reproducible": bool(cmp_report.get("identical", False)),
        "gerber_compare": cmp_report,
        "deliverables": deliverables,
        "sha256": sha_map,
        "blocking_reasons": blocking,
    }
    manifest_path = out / "RELEASE_MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    deliverables["release_manifest"] = str(manifest_path)

    return FabReleaseResult(
        ok=len(blocking) == 0,
        out_dir=str(out),
        board_path=str(bp),
        drc_errors=drc_total,
        drc_unwaived_errors=drc_unwaived,
        erc_errors=erc_total,
        erc_unwaived_errors=erc_unwaived,
        gerber_reproducible=bool(cmp_report.get("identical", False)),
        gerber_compare=cmp_report,
        deliverables=deliverables,
        sha256=sha_map,
        blocking_reasons=blocking,
    )
