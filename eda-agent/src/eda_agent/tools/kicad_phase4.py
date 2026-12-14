# SPDX-License-Identifier: Apache-2.0
"""MCP tools for Phase 4 KiCad engineering capabilities.

Exposes:
  1. ``kicad_generate_ipc7351_footprint``: IPC-7351B ``.kicad_mod`` synthesis + 0-``Rescue`` CLI gate
  2. ``kicad_generate_multi_unit_symbol``: Multi-unit ``.kicad_sym`` synthesis + SVG CLI gate
  3. ``kicad_fab_release``: Manufacturer-ready release pack + ``scipy.ndimage`` Gerber pixel diff + ``WAIVERS.md``
  4. ``kicad_sch_macro_edit``: Batch P1-safe schematic edits + ``>20%`` deletion gate + isolated git snapshot + Delta ERC
  5. ``kicad_audit_schematic_rules``: 12 electrical/BOM/datasheet ``schlint`` rules + optional Delta ERC
  6. ``kicad_spice_simulate_isolated``: Crash-isolated ``ngspice.dll`` subprocess (Windows Job Object, ``TH_MIN_MAX``,
     ``.param`` sweep, and Middlebrook/Tian stability loop gain)
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

__all__ = ["register_kicad_phase4_tools"]


def register_kicad_phase4_tools(mcp) -> None:
    """Register the 6 Phase 4 KiCad engineering MCP tools."""

    @mcp.tool()
    async def kicad_generate_ipc7351_footprint(
        family: str,
        name: str,
        params: dict[str, Any] | None = None,
        output_path: str = "",
        verify_no_rescue: bool = True,
    ) -> dict[str, Any]:
        """Synthesize an IPC-7351B KiCad 10 footprint (``.kicad_mod``) and verify 0 ``Rescue`` items.

        Uses stock KiCad 10 canonical layer names (``F.SilkS``, ``F.Fab``, ``F.CrtYd``, never
        ``F.Silkscreen``), automatic QFN exposed-pad thermal paste window gridding (~60% coverage),
        and optional live verification via ``kicad-cli fp upgrade``.

        Args:
            family: One of ``"chip_passive"``, ``"dual_smd"``, ``"qfn"``, ``"sot"``, ``"bga"``.
            name: Footprint name (e.g. ``"R_0603_IPC"``, ``"QFN-32-1EP_5x5mm_P0.5mm"``).
            params: Family-specific dimensional keyword arguments (mm) from the manufacturer datasheet.
            output_path: Optional ``.kicad_mod`` destination file path to write on disk.
            verify_no_rescue: If True and ``kicad-cli`` is installed, run ``kicad-cli fp upgrade``
                to prove 0 items land on the ``Rescue`` layer.
        """
        from eda_agent.libgen import (
            generate_bga,
            generate_chip_passive,
            generate_dual_smd,
            generate_qfn,
            generate_sot,
            verify_footprint_no_rescue,
        )

        fam = (family or "").strip().lower()
        fp_name = (name or "").strip()
        if not fam or not fp_name:
            return {
                "ok": False,
                "reason": "Both family (chip_passive/dual_smd/qfn/sot/bga) and footprint name are required.",
            }
        dispatch = {
            "chip_passive": generate_chip_passive,
            "dual_smd": generate_dual_smd,
            "qfn": generate_qfn,
            "sot": generate_sot,
            "bga": generate_bga,
        }
        gen = dispatch.get(fam)
        if gen is None:
            return {
                "ok": False,
                "reason": f"Unsupported IPC-7351B family {family!r}; choose from {sorted(dispatch)}.",
            }
        kw = dict(params or {})
        if fam == "bga" and "skip_balls" in kw and isinstance(kw["skip_balls"], list):
            kw["skip_balls"] = set(kw["skip_balls"])
        try:
            res = gen(fp_name, **kw)
        except (TypeError, ValueError) as exc:
            return {
                "ok": False,
                "reason": f"Invalid parameters for IPC-7351B {fam} generator: {exc}",
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"IPC-7351B footprint synthesis failed: {exc}",
            }

        written_path = None
        if (output_path or "").strip():
            try:
                p = Path(output_path).expanduser().resolve()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(res.sexpr, encoding="utf-8")
                written_path = str(p)
            except OSError as exc:
                return {
                    "ok": False,
                    "reason": f"Failed to write generated footprint to {output_path}: {exc}",
                }

        rescue_check = None
        if verify_no_rescue:
            try:
                rescue_check = verify_footprint_no_rescue(res.sexpr, name=fp_name)
            except Exception as exc:  # noqa: BLE001
                rescue_check = {"ok": False, "error": str(exc)}

        return {
            "ok": True,
            "name": res.name,
            "family": res.family,
            "pad_count": res.pad_count,
            "courtyard_bbox_mm": list(res.courtyard_bbox_mm),
            "paste_grid": asdict(res.paste_grid) if res.paste_grid is not None else None,
            "output_path": written_path,
            "rescue_verification": rescue_check,
            "sexpr": res.sexpr,
        }

    @mcp.tool()
    async def kicad_generate_multi_unit_symbol(
        name: str,
        units: list[dict[str, Any]],
        reference: str = "U",
        footprint: str = "",
        datasheet: str = "",
        description: str = "",
        mpn: str = "",
        units_interchangeable: bool = False,
        output_path: str = "",
        verify_svg: bool = True,
    ) -> dict[str, Any]:
        """Synthesize a single- or multi-unit KiCad 10 symbol library (``.kicad_sym``) and verify via ``kicad-cli``.

        Supports banked MCUs/FPGAs/op-amps (e.g. Unit A = Power, Unit B = Bank 0, Unit C = Bank 1)
        with IEEE-aligned pins, power pins, duplicate-pin rejection, and optional SVG export check.

        Args:
            name: Symbol name (e.g. ``"STM32G474RET6"`` or ``"OPA2197"``).
            units: List of unit dicts, each containing ``unit_index`` (int >= 1), ``pins`` (list of
                ``{number, name, electrical_type, side}`` dicts), and optional ``title``/``width_mm``.
            reference: Reference prefix (default ``"U"``).
            footprint: Default KiCad footprint string (``Lib:Footprint``).
            datasheet: Datasheet URL or path.
            description: Short human description.
            mpn: Manufacturer Part Number property.
            units_interchangeable: True for symmetric multi-gate/dual-opamp units.
            output_path: Optional ``.kicad_sym`` destination file path.
            verify_svg: If True and ``kicad-cli`` is installed, verify SVG export via ``kicad-cli sym export svg``.
        """
        from eda_agent.libgen import (
            SymbolUnitSpec,
            build_multi_unit_symbol,
            verify_symbol_lib_with_kicad_cli,
        )

        sym_name = (name or "").strip()
        if not sym_name or not units:
            return {
                "ok": False,
                "reason": "Both symbol name and a non-empty units list are required.",
            }
        try:
            def _normalize_pins(raw_pins: list[dict[str, Any]], body_w: float, body_h: float) -> tuple[list[dict[str, Any]], float, float]:
                if all("x_mm" in p and "y_mm" in p and "angle" in p for p in raw_pins):
                    return raw_pins, body_w, body_h
                buckets: dict[str, list[dict[str, Any]]] = {"left": [], "right": [], "top": [], "bottom": []}
                for p in raw_pins:
                    side = str(p.get("side") or "left").strip().lower()
                    if side not in buckets:
                        side = "left"
                    buckets[side].append(p)
                max_lr = max(len(buckets["left"]), len(buckets["right"]), 1)
                max_tb = max(len(buckets["top"]), len(buckets["bottom"]), 1)
                eff_h = max(body_h, (max_lr + 1) * 2.54)
                eff_w = max(body_w, (max_tb + 1) * 2.54, 10.16)
                eff_w = round(eff_w / 2.54) * 2.54
                eff_h = round(eff_h / 2.54) * 2.54
                pin_len = 2.54
                out: list[dict[str, Any]] = []
                for side, angle in (("left", 0), ("right", 180), ("top", 270), ("bottom", 90)):
                    items = buckets[side]
                    k = len(items)
                    for j, p in enumerate(items):
                        offset = (j - (k - 1) / 2.0) * 2.54
                        if side == "left":
                            x, y = -(eff_w / 2.0 + pin_len), -offset
                        elif side == "right":
                            x, y = (eff_w / 2.0 + pin_len), -offset
                        elif side == "top":
                            x, y = offset, (eff_h / 2.0 + pin_len)
                        else:
                            x, y = offset, -(eff_h / 2.0 + pin_len)
                        out.append({
                            "number": str(p.get("number", "")),
                            "name": str(p.get("name", "")),
                            "x_mm": round(x, 4),
                            "y_mm": round(y, 4),
                            "angle": int(p.get("angle", angle)),
                            "length_mm": float(p.get("length_mm", pin_len)),
                            "type": str(p.get("type") or p.get("electrical_type") or "passive"),
                        })
                return out, eff_w, eff_h

            unit_specs: list[SymbolUnitSpec] = []
            for idx, u in enumerate(units, start=1):
                if not isinstance(u, dict):
                    raise TypeError(f"Unit entry #{idx} must be a dict.")
                bw = float(u.get("body_w_mm", 10.16))
                bh = float(u.get("body_h_mm", 7.62))
                norm_pins, bw, bh = _normalize_pins(list(u.get("pins") or ()), bw, bh)
                unit_specs.append(
                    SymbolUnitSpec(
                        unit_index=int(u.get("unit_index", idx)),
                        pins=norm_pins,
                        body_w_mm=bw,
                        body_h_mm=bh,
                        title=str(u.get("title") or ""),
                    )
                )
            res = build_multi_unit_symbol(
                sym_name,
                unit_specs,
                reference=reference or "U",
                footprint=footprint or "",
                datasheet=datasheet or "",
                description=description or "",
                mpn=mpn or "",
                units_interchangeable=bool(units_interchangeable),
            )
        except (TypeError, ValueError, KeyError) as exc:
            return {
                "ok": False,
                "reason": f"Invalid multi-unit symbol specification: {exc}",
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"Multi-unit symbol synthesis failed: {exc}",
            }

        written_path = None
        if (output_path or "").strip():
            try:
                p = Path(output_path).expanduser().resolve()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(res.sexpr, encoding="utf-8")
                written_path = str(p)
            except OSError as exc:
                return {
                    "ok": False,
                    "reason": f"Failed to write generated symbol library to {output_path}: {exc}",
                }

        cli_check = None
        if verify_svg:
            try:
                cli_check = verify_symbol_lib_with_kicad_cli(res.sexpr, name=sym_name)
            except Exception as exc:  # noqa: BLE001
                cli_check = {"ok": False, "error": str(exc)}

        return {
            "ok": True,
            "name": res.name,
            "unit_count": res.unit_count,
            "pin_count": res.pin_count,
            "unit_boxes_mm": {str(k): list(v) for k, v in res.unit_boxes_mm.items()},
            "output_path": written_path,
            "cli_verification": cli_check,
            "sexpr": res.sexpr,
        }

    @mcp.tool()
    async def kicad_fab_release(
        board_path: str,
        out_dir: str,
        schematic_path: str = "",
        waivers: list[dict[str, Any]] | None = None,
        allow_unwaived_drc: bool = False,
        allow_unwaived_erc: bool = False,
        verify_reproducibility: bool = True,
        compare_against_gerber_dir: str = "",
        git_snapshot: bool = False,
    ) -> dict[str, Any]:
        """Build a manufacturer-ready KiCad fabrication release pack with strict DRC/ERC parity and Gerber pixel diff.

        Exports Gerbers, Excellon drills, IPC-2581/ODB++, BOM, Pick-and-Place POS (with rotation offsets),
        generates ``WAIVERS.md`` and ``MANIFEST.json`` with SHA-256 digests, enforces strict DRC/ERC
        gates (unless explicitly waived), and optionally computes a ``scipy.ndimage`` Gerber pixel diff
        against a baseline Gerber directory plus an isolated ``GIT_INDEX_FILE`` snapshot.

        Args:
            board_path: Path to the ``.kicad_pcb`` board file.
            out_dir: Destination directory for the fabrication release package.
            schematic_path: Optional ``.kicad_sch`` root schematic path for ERC parity.
            waivers: Optional list of waiver dicts (``code``, ``reason``, ``approved_by``, optional ``scope``).
            allow_unwaived_drc: If False (default), block release when unwaived DRC errors exist.
            allow_unwaived_erc: If False (default), block release when unwaived ERC errors exist.
            verify_reproducibility: If True, verify deterministic SHA-256 artifact reproducibility.
            compare_against_gerber_dir: Optional baseline Gerber folder for ``scipy.ndimage`` pixel diff.
            git_snapshot: If True, record an isolated git snapshot under ``refs/eai/snapshots`` without
                touching the user's staging index.
        """
        from eda_agent.core.sch_macro_edit import create_isolated_git_snapshot
        from eda_agent.placer.release.fab_release import (
            ReleaseWaiver,
            build_fab_release,
            compare_gerber_dirs,
        )

        bp = (board_path or "").strip()
        od = (out_dir or "").strip()
        if not bp or not od:
            return {
                "ok": False,
                "reason": "Both board_path (.kicad_pcb) and out_dir are required to build a fab release.",
            }
        b_file = Path(bp).expanduser().resolve()
        if not b_file.is_file():
            return {
                "ok": False,
                "reason": f"Board file does not exist at {b_file}.",
            }
        s_file = Path(schematic_path).expanduser().resolve() if (schematic_path or "").strip() else None
        if s_file is not None and not s_file.is_file():
            return {
                "ok": False,
                "reason": f"Schematic file does not exist at {s_file}.",
            }

        waiver_objs: list[ReleaseWaiver] = []
        for w in waivers or ():
            if not isinstance(w, dict):
                continue
            rule_type = str(w.get("rule_type") or w.get("code") or "").strip()
            rationale = str(w.get("rationale") or w.get("reason") or "").strip()
            if not rule_type or not rationale:
                continue
            raw_kind = str(w.get("kind") or w.get("scope") or "drc").strip().lower()
            kinds = ("drc", "erc") if raw_kind == "all" else ((raw_kind,) if raw_kind in ("drc", "erc") else ("drc",))
            for k in kinds:
                waiver_objs.append(
                    ReleaseWaiver(
                        kind=k,
                        rule_type=rule_type,
                        rationale=rationale,
                        approved_by=str(w.get("approved_by") or "engineer"),
                    )
                )

        snap_info = None
        if git_snapshot:
            try:
                files = [b_file] + ([s_file] if s_file else [])
                snap = create_isolated_git_snapshot(files, label="fab-release")
                snap_info = asdict(snap)
            except Exception as exc:  # noqa: BLE001
                snap_info = {"ok": False, "error": str(exc)}

        try:
            res = build_fab_release(
                b_file,
                Path(od).expanduser().resolve(),
                schematic_path=s_file,
                waivers=waiver_objs or None,
                allow_unwaived_drc=bool(allow_unwaived_drc),
                allow_unwaived_erc=bool(allow_unwaived_erc),
                verify_reproducibility=bool(verify_reproducibility),
            )
            payload = asdict(res)
            if (compare_against_gerber_dir or "").strip():
                base_dir = Path(compare_against_gerber_dir).expanduser().resolve()
                new_gerber_dir = Path(res.out_dir) / "gerbers"
                if base_dir.is_dir() and new_gerber_dir.is_dir():
                    payload["gerber_diff"] = compare_gerber_dirs(base_dir, new_gerber_dir)
                else:
                    payload["gerber_diff"] = {
                        "ok": False,
                        "reason": f"Baseline or output gerber directory missing ({base_dir} vs {new_gerber_dir}).",
                    }
            if snap_info is not None:
                payload["git_snapshot"] = snap_info
            return {
                "ok": bool(res.ok),
                "reason": "; ".join(res.blocking_reasons) if res.blocking_reasons else "",
                **payload,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"Fabrication release build failed: {exc}",
            }

    @mcp.tool()
    async def kicad_sch_macro_edit(
        sch_path: str,
        ops: list[dict[str, Any]],
        out_path: str = "",
        verify_delta_erc: bool = False,
        allow_large_deletion: bool = False,
        git_snapshot: bool = False,
        backend: str = "auto",
    ) -> dict[str, Any]:
        """Apply P1-safe batch schematic macro edits to a ``.kicad_sch`` file with ``>20%`` deletion guard and Delta ERC.

        Supports setting symbol properties (Value, Footprint, MPN, Datasheet), adding wires, labels,
        global labels, power flags, and removing symbols, automatically refusing silent bulk deletions
        (>20% symbol drop unless ``allow_large_deletion=True``) and optionally capturing an isolated
        ``GIT_INDEX_FILE`` snapshot and running Delta ERC.

        Args:
            sch_path: Path to the source ``.kicad_sch`` file.
            ops: Non-empty list of macro operation dicts (each with ``kind`` in
                ``{"set_property", "rename_net_label", "set_dnp", "add_no_connect"}``,
                plus ``target``, ``key``, ``value``, ``x_mm``, ``y_mm`` as applicable).
            out_path: Optional destination ``.kicad_sch`` path (defaults to in-place update of ``sch_path``).
            verify_delta_erc: If True, run ``kicad-cli sch erc`` before and after to report net-new ERC items.
            allow_large_deletion: Must be True to permit deleting >20% of schematic symbols.
            git_snapshot: If True, save an isolated snapshot ref under ``refs/eai/snapshots`` before writing.
            backend: S-expression backend (``"auto"``, ``"sexpr"``, or ``"kicad_sch_api"``).
        """
        from eda_agent.core.sch_macro_edit import apply_sch_macro_edits

        sp = (sch_path or "").strip()
        if not sp or not ops:
            return {
                "ok": False,
                "reason": "Both sch_path (.kicad_sch) and a non-empty ops list are required.",
            }
        s_file = Path(sp).expanduser().resolve()
        if not s_file.is_file():
            return {
                "ok": False,
                "reason": f"Schematic file does not exist at {s_file}.",
            }
        norm_ops = []
        for raw in ops:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            if "kind" not in item and "op" in item:
                item["kind"] = item.pop("op")
            if "target" not in item and "ref" in item:
                item["target"] = item.pop("ref")
            if "key" not in item and "name" in item:
                item["key"] = item.pop("name")
            norm_ops.append(item)
        if not norm_ops or any("kind" not in item for item in norm_ops):
            return {
                "ok": False,
                "reason": "Each macro edit operation must be a dict with 'kind' (e.g. 'set_property').",
            }
        try:
            res = apply_sch_macro_edits(
                s_file,
                norm_ops,
                out_path=Path(out_path).expanduser().resolve() if (out_path or "").strip() else None,
                verify_delta_erc=bool(verify_delta_erc),
                allow_large_deletion=bool(allow_large_deletion),
                git_snapshot=bool(git_snapshot),
                backend=(backend or "auto").strip(),
            )
            payload = asdict(res)
            return {
                "ok": bool(res.ok),
                "reason": str(res.error or "") if not res.ok else "",
                **payload,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"Schematic macro edit failed: {exc}",
            }

    @mcp.tool()
    async def kicad_audit_schematic_rules(
        sch_path: str,
        datasheet_checks: list[dict[str, Any]] | None = None,
        compare_before_sch_path: str = "",
    ) -> dict[str, Any]:
        """Run the 12-rule electrical/BOM/datasheet schematic linter (``schlint``) and optional Delta ERC.

        Checks SCH01..SCH12: missing decoupling, I2C pull-up presence, floating inputs, duplicate
        refdes, missing values/footprints, passive value sanity, power-rail short detection
        (``PWR_FLAG``-aware), pin-level datasheet expectations, and optional before/after Delta ERC
        via ``kicad-cli sch erc``.

        Args:
            sch_path: Path to the ``.kicad_sch`` file to audit.
            datasheet_checks: Optional list of structured pin/rail datasheet verification expectations.
            compare_before_sch_path: Optional baseline ``.kicad_sch`` path to compute Delta ERC regressions.
        """
        from eda_agent.core.kicad_schematic_audit import (
            audit_schematic_rules,
            run_delta_erc,
        )

        sp = (sch_path or "").strip()
        if not sp:
            return {
                "ok": False,
                "reason": "Provide sch_path pointing to a .kicad_sch file to audit schematic rules.",
            }
        s_file = Path(sp).expanduser().resolve()
        if not s_file.is_file():
            return {
                "ok": False,
                "reason": f"Schematic file does not exist at {s_file}.",
            }
        try:
            report = audit_schematic_rules(s_file, datasheet_checks=datasheet_checks or None)
            delta = None
            if (compare_before_sch_path or "").strip():
                b_file = Path(compare_before_sch_path).expanduser().resolve()
                if b_file.is_file():
                    delta = run_delta_erc(b_file, s_file)
                else:
                    delta = {"ok": False, "reason": f"Baseline schematic does not exist at {b_file}."}
            return {
                "ok": True,
                "sch_path": str(s_file),
                "delta_erc": delta,
                **report,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"Schematic rules audit failed: {exc}",
            }

    @mcp.tool()
    async def kicad_spice_simulate_isolated(
        netlist: str,
        mode: str = "raw",
        param_name: str = "",
        param_values: list[Any] | None = None,
        driver_node: str = "",
        return_node: str = "",
        ac_sweep: str = ".ac dec 20 1 10Meg",
        timeout_s: float = 30.0,
        max_memory_mb: int = 512,
        max_points: int = 400,
    ) -> dict[str, Any]:
        """Run crash-isolated ``ngspice.dll`` SPICE simulation inside a Windows Job Object subprocess.

        Never loads ``ngspice.dll`` in the MCP server process (100% crash-fuzz survival). Supports:
          - ``mode="raw"``: standard ``.op`` / ``.dc`` / ``.ac`` / ``.tran`` with ``TH_MIN_MAX`` waveform thinning
          - ``mode="param_sweep"``: multi-value ``.param`` sweep across ``param_values``
          - ``mode="loop_gain"``: Middlebrook/Tian dual-injection stability analysis (returns phase margin,
            gain margin, and crossover frequency)

        Args:
            netlist: Full SPICE netlist text (including ``.end``).
            mode: ``"raw"`` (default), ``"param_sweep"``, or ``"loop_gain"``.
            param_name: Parameter name to sweep (required when ``mode="param_sweep"``).
            param_values: List of numeric/string values for ``param_sweep``.
            driver_node: Feedback loop driver node name (required when ``mode="loop_gain"``).
            return_node: Feedback loop return node name (required when ``mode="loop_gain"``).
            ac_sweep: AC sweep card for ``loop_gain`` (default ``".ac dec 20 1 10Meg"``).
            timeout_s: Hard subprocess wall-clock timeout in seconds (default 30.0).
            max_memory_mb: Hard Windows Job Object memory cap in MB (default 512).
            max_points: ``TH_MIN_MAX`` decimation cap per vector (default 400).
        """
        from eda_agent.spice import (
            run_loop_gain_isolated,
            run_param_sweep_isolated,
            run_spice_isolated,
        )

        nl = (netlist or "").strip()
        if not nl:
            return {
                "ok": False,
                "reason": "Provide a non-empty SPICE netlist string to run isolated ngspice simulation.",
            }
        m = (mode or "raw").strip().lower()
        t_lim = max(1.0, min(300.0, float(timeout_s)))
        mem_lim = max(64, min(4096, int(max_memory_mb)))
        pts_lim = max(20, min(5000, int(max_points)))
        try:
            if m == "raw":
                res = run_spice_isolated(
                    nl, timeout_s=t_lim, max_memory_mb=mem_lim, max_points=pts_lim
                )
                payload = asdict(res)
                return {
                    "ok": bool(res.ok),
                    "reason": str(res.error or "") if not res.ok else "",
                    **payload,
                }
            if m == "param_sweep":
                if not (param_name or "").strip() or not param_values:
                    return {
                        "ok": False,
                        "reason": "param_sweep mode requires both param_name and a non-empty param_values list.",
                    }
                res = run_param_sweep_isolated(
                    nl,
                    param_name.strip(),
                    list(param_values),
                    timeout_s=t_lim,
                    max_memory_mb=mem_lim,
                    max_points=pts_lim,
                )
                return {
                    "ok": bool(res.get("ok", True)),
                    "reason": str(res.get("error") or "") if not res.get("ok", True) else "",
                    **res,
                }
            if m == "loop_gain":
                if not (driver_node or "").strip() or not (return_node or "").strip():
                    return {
                        "ok": False,
                        "reason": "loop_gain mode requires both driver_node and return_node names.",
                    }
                res = run_loop_gain_isolated(
                    nl,
                    driver_node.strip(),
                    return_node.strip(),
                    ac_sweep=(ac_sweep or ".ac dec 20 1 10Meg").strip(),
                    timeout_s=t_lim,
                    max_memory_mb=mem_lim,
                )
                return {
                    "ok": bool(res.get("ok", True)),
                    "reason": str(res.get("error") or "") if not res.get("ok", True) else "",
                    **res,
                }
            return {
                "ok": False,
                "reason": f"Unsupported SPICE mode {mode!r}; use 'raw', 'param_sweep', or 'loop_gain'.",
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "reason": f"Isolated ngspice simulation failed: {exc}",
            }
