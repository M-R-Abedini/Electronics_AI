# SPDX-License-Identifier: MIT
"""The one placed-board -> routed-board chain shared by ``place_board`` and the benchmarks.

Before this module the benchmark had its own copy of the chain and it drifted from the product:
it skipped S6a entirely on boards with more than six differential pairs (a temporary cap from
Phase 1, ``31c2cf8``), routed with default options instead of the run strategy, kept locked copper
the product strips, and never cleaned the silkscreen legend. A benchmark that measures a different
pipeline than the user runs cannot tell whether an engine change helped.

Everything here is the product's behaviour moved verbatim; the benchmark now calls the same
functions with the product's defaults. Every stage records whether it ran, was skipped (and why)
or failed, and the effective settings are returned so two runs can be compared field by field.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from ..io.kicad import (
    KiCadAdapterError,
    lock_routing_copy,
    read_board,
    run_helper,
    write_board,
)
from ..route import s6a as s6a_mod
from ..route import s6b as s6b_mod
from ..route.check import RouteCheckError, route_check
from ..route.freerouting import RouterConfig

# Bump when the chain's behaviour changes, so cached benchmark routes from an older chain are not reused.
ROUTE_CHAIN_VERSION = 1


def write_placed(src, candidate, target, *, intent, silkscreen_policy: str, fab_profile: str, dru_rules,
                 eco_preserve: bool = False, cold: bool = False, keep_placement: bool = False,
                 result_out: dict | None = None) -> Path:
    """Write a placement for routing exactly as ``place_board`` does (routing stripped, zones unfilled,
    silkscreen legend cleaned per policy)."""
    from .. import silkscreen as silk_mod

    cfg = silk_mod.build_config(candidate, intent, policy=silkscreen_policy, fab_profile=fab_profile,
                                dru_rules=dru_rules)
    return write_board(src, candidate, target, strip_routing=not eco_preserve, strip_zones=cold,
                       unfill_zones=not eco_preserve, preserve_outside_routing=eco_preserve,
                       # keep_placement routes around locked pre-route copper instead of deleting it
                       keep_locked_routing=keep_placement,
                       clean_silkscreen=silkscreen_policy != "off", silkscreen_config=cfg, result_out=result_out)


def post_route_legend(routed_pcb: Path, cfg: dict, root: Path, layout, *, fab_profile: str, dru_rules) -> dict:
    """Re-run the silkscreen legend cleanup on routed copper (vias moved under texts). Returns the
    silkscreen report, or ``{}`` when there was nothing to clean."""
    from .. import silkscreen as silk_mod

    if not routed_pcb.is_file():
        return {}
    with routed_pcb.open("rb") as artifact_file:
        if not artifact_file.read(32).lstrip().startswith(b"(kicad_pcb"):
            return {}
    pr_cfg = root / "post_route_silk_cfg.json"
    pr_out = root / "post_route_silk_out.json"
    pr_cfg.write_text(json.dumps(cfg), encoding="utf-8")
    run_helper("clean_silkscreen", routed_pcb, pr_cfg, routed_pcb, pr_out)
    result = json.loads(pr_out.read_text(encoding="utf-8"))
    if not isinstance(result, dict) or result.get("skipped"):
        return {}
    texts = result.pop("post_texts", [])
    result.update(post_route_via_fixup=True, density=cfg["density"],
                  audit=silk_mod.audit_texts(texts, fab_profile=fab_profile, rules=layout.rules, board=layout,
                                             dru_rules=dru_rules))
    return result


def chain_settings(strategy: dict, *, s6a: bool, eco_preserve: bool, router_timeout_s,
                   router_config: RouterConfig | None, legend: dict | None, legend_in_route: bool) -> dict:
    """The effective settings that decide the routed result (compared field by field in parity checks)."""
    return {
        "route_chain_version": ROUTE_CHAIN_VERSION,
        "stackup_policy": strategy["stackup_policy"],
        "s6a": bool(s6a) and not eco_preserve,
        "s6a_escape_signals": strategy["s6a_escape_signals"],
        "s6a_microvia": strategy["s6a_microvia"],
        "s6a_power_first": strategy["s6a_power_first"],
        "s6a_mains_highways": strategy["s6a_mains_highways"],
        "eco_preserve": bool(eco_preserve),
        "restrict_hv_power_outer": strategy["hv_outer_only"] != "off",
        "fast_net_layer_lock": strategy["fast_net_layer_lock"],
        "closed_loop_repair": strategy["closed_loop_repair"],
        "router_timeout_s": router_timeout_s,
        "router_max_passes": router_config.max_passes if router_config is not None else None,
        "legend": None if legend is None else ("in_route" if legend_in_route else "after_route"),
    }


def route_chain(route_input, *, src, intent, strategy: dict, out_root: Path, board_name: str,
                router_timeout_s: int | None = None, router_config: RouterConfig | None = None,
                s6a: bool = True, eco_preserve: bool = False, legend: dict | None = None,
                legend_in_route: bool = True, include_fill: bool = False) -> dict:
    """S6b planes -> S6a critical copper -> route_check -> legend, on files.

    ``strategy`` is an effective strategy (``normalize_strategy``). ``legend`` carries
    ``cfg``/``layout``/``fab_profile``/``dru_rules`` for the post-route silkscreen cleanup, or is
    ``None`` when the silkscreen policy is off. With ``legend_in_route`` the cleanup runs inside
    route_check (before its final DRC), as ``place_board`` does when it reviews the result.

    Returns ``result`` (the route_check report or None), ``saved`` (the routed board read back),
    ``s6a_summary``, ``silk``, ``error``, ``stages`` (one row per stage: ran/skipped/failed with a
    reason and seconds), ``settings`` and ``s6b_state``.
    """
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    settings = chain_settings(strategy, s6a=s6a, eco_preserve=eco_preserve, router_timeout_s=router_timeout_s,
                              router_config=router_config, legend=legend, legend_in_route=legend_in_route)
    stages: list[dict] = []
    silk: dict = {}
    s6b_state: dict = {}
    stage = None
    current = "s6b"
    route_input = Path(route_input)

    def record(name, status, reason="", t0=None, **extra):
        row = {"stage": name, "status": status, "reason": reason}
        if t0 is not None:
            row["seconds"] = round(time.monotonic() - t0, 2)
        row.update(extra)
        stages.append(row)

    def legend_hook(routed_pcb):
        silk.update(post_route_legend(Path(routed_pcb), legend["cfg"], out_root, legend["layout"],
                                      fab_profile=legend["fab_profile"], dru_rules=legend["dru_rules"]))

    try:
        t0 = time.monotonic()
        if eco_preserve:
            record("s6b", "skipped", "eco_preserve")
        elif strategy["stackup_policy"] != "propose":
            record("s6b", "skipped", f"stackup_policy={strategy['stackup_policy']}")
        else:
            route_input, staged = s6b_mod.stage_planes(route_input, out_root / "s6b", intent)
            s6b_state.update(staged)
            record("s6b", "ran", "", t0, zones_added=staged.get("zones_added"),
                   keepouts_added=staged.get("keepouts_added"))

        t0 = time.monotonic()
        current = "s6a"
        if eco_preserve:
            route_input = lock_routing_copy(Path(route_input), out_root / f"{board_name}.eco_locked.kicad_pcb")
            record("eco_lock", "ran", "", t0)
            record("s6a", "skipped", "eco_preserve")
        elif not s6a:
            record("s6a", "skipped", "s6a=False")
        else:
            stage = s6a_mod.apply_to_board(
                route_input, intent, out_root / "s6a",
                escape_signals=strategy["s6a_escape_signals"],
                microvia=strategy["s6a_microvia"],
                power_first=strategy["s6a_power_first"],
                mains_highways=strategy["s6a_mains_highways"],
            )
            applied = bool(stage.get("applied") and stage.get("s6a_board"))
            if applied:
                route_input = Path(stage["s6a_board"])
            record("s6a", "ran" if applied else "not_applied", "" if applied else str(stage.get("reason") or ""),
                   t0, diff_pairs=len((intent or {}).get("diff_pairs") or ()))

        t0 = time.monotonic()
        current = "route_check"
        hook = legend_hook if (legend is not None and legend_in_route) else None
        result = route_check(route_input, out_dir=out_root / "route", reference_board=src,
                             router_timeout_s=router_timeout_s, config=router_config, intent=intent,
                             restrict_hv_power_outer=settings["restrict_hv_power_outer"],
                             fast_net_layer_lock=strategy["fast_net_layer_lock"],
                             closed_loop_repair=strategy["closed_loop_repair"],
                             **({"postprocess": hook} if hook is not None else {}))
        metrics = result.get("metrics") or {}
        record(
            "route_check", "ran", "", t0,
            router_stop=metrics.get("router_stop"),
            router_passes=metrics.get("router_passes"),
            initial_router_stop=metrics.get("initial_router_stop"),
            initial_router_passes=metrics.get("initial_router_passes"),
            deterministic=metrics.get("deterministic"),
        )
        routed_path = Path(result["artifacts"]["routed_board"])
        current = "silk_legend"
        if legend is None:
            record("silk_legend", "skipped", "silkscreen_policy=off")
        elif legend_in_route:
            record("silk_legend", "ran" if silk else "not_applied", "inside route_check, before the final DRC")
        else:
            t0 = time.monotonic()
            legend_hook(routed_path)
            record("silk_legend", "ran" if silk else "not_applied", "after route_check", t0)
        saved = read_board(routed_path, **({"include_fill": True} if include_fill else {}))
        summary = None
        if stage is not None:
            summary = {k: v for k, v in stage.items() if k not in ("live_taps", "report")}
            if stage["applied"] and stage["live_taps"]:
                summary["tap_fill_after_ses"] = s6a_mod.verify_taps_after_route(routed_path, stage["live_taps"])
        return {"result": result, "saved": saved, "s6a_summary": summary, "silk": silk, "error": None,
                "stages": stages, "settings": settings, "s6b_state": s6b_state}
    except s6b_mod.S6bError as exc:
        s6b_state["error"] = str(exc)
        record(current, "failed", str(exc)[:300])
        error = f"S6b: {exc}"
    except (RouteCheckError, KiCadAdapterError) as exc:
        record(current, "failed", str(exc)[:300])
        error = str(exc)
    return {"result": None, "saved": None, "s6a_summary": None, "silk": {}, "error": error,
            "stages": stages, "settings": settings, "s6b_state": s6b_state}


def trial_route_candidate(
    src: str | Path,
    candidate,
    *,
    intent: dict,
    strategy: dict,
    out_root: str | Path,
    board_name: str,
    max_passes: int = 2,
    timeout_s: int = 300,
) -> dict:
    """Fast deterministic 2-pass trial route for candidate selection (PR 2A).

    - On 4+ layer boards with dedicated inner planes, runs taps-only S6a (pairs/links/escapes/
      mains/rf/bus disabled) so plane-coupled SMD pads are not artificially starved of vias.
    - On 2-layer / non-plane boards, skips S6a completely.
    - Runs ``route_check(..., trial_mode=True)`` (2 passes + 1-pass sanitize + wipeout check)
      and audits ``lint.audit(..., include_fill=True)`` + ``interfaces`` on the saved board.
    """
    from ..eval import lint as lint_mod
    from ..route import dru as dru_mod
    from ..route.check import plane_zone_layers

    t0 = time.monotonic()
    src_path = Path(src).resolve()
    root = Path(out_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    dru_rules = dru_mod.extract_effective_rules(src_path.with_suffix(".kicad_dru"))
    has_inner_planes = len(candidate.copper_layers) >= 4 and bool(plane_zone_layers(candidate))
    s6a_mode = "taps_only" if has_inner_planes else "skipped"
    try:
        placed_path = write_placed(
            src_path,
            candidate,
            root / "input" / f"{board_name}.trial.kicad_pcb",
            intent=intent,
            silkscreen_policy="off",
            fab_profile="ipc_standard",
            dru_rules=dru_rules,
        )
        route_in = placed_path
        s6a_t0 = time.monotonic()
        s6a_applied = False
        if has_inner_planes:
            stage = s6a_mod.apply_to_board(
                placed_path,
                intent,
                root / "s6a",
                pairs=False,
                links=False,
                taps=True,
                escapes=False,
                mains_highways=False,
                rf_traces=False,
                bus_match=False,
                return_path_guard=False,
                microvia=strategy["s6a_microvia"],
            )
            if stage.get("applied") and stage.get("s6a_board"):
                route_in = Path(stage["s6a_board"])
                s6a_applied = True
        s6a_s = round(time.monotonic() - s6a_t0, 2)
        cfg = RouterConfig(neck_width_um=0.0, max_passes=max_passes, deterministic=True)
        res = route_check(
            route_in,
            out_dir=root / "route",
            reference_board=src_path,
            router_timeout_s=timeout_s,
            config=cfg,
            intent=intent,
            restrict_hv_power_outer=strategy["hv_outer_only"] != "off",
            fast_net_layer_lock=strategy["fast_net_layer_lock"],
            trial_mode=True,
        )
        metrics = res.get("metrics") or {}
        routed_path = Path(res["artifacts"]["routed_board"])
        saved = read_board(routed_path, include_fill=True)
        lint_rep = lint_mod.audit(saved, intent)
        lint_raw = float(lint_rep.get("raw_score", lint_rep.get("score", 0.0)))
        iface_sum = (res.get("interfaces") or {}).get("summary") or {}
        sanit = (res.get("stages") or {}).get("sanitize") or {}
        wipeout = bool((sanit.get("via_wipeout") or {}).get("wipeout"))
        domains_open = iface_sum.get("domains_open") or {}
        return {
            "error": None,
            "s6a_mode": s6a_mode,
            "s6a_applied": s6a_applied,
            "s6a_s": s6a_s,
            "coverage": float(metrics.get("coverage") or 0.0),
            "unrouted": int(metrics.get("unrouted") or 0),
            "denominator": int(metrics.get("denominator") or 0),
            "drc_router_caused": int(metrics.get("drc_router_caused") or 0),
            "drc_new_non_routing": int(metrics.get("drc_new_non_routing") or 0),
            "sanitize_via_wipeout": wipeout,
            "lint_raw_score": round(lint_raw, 2),
            "lint_critical": int(lint_rep.get("critical_errors") or 0),
            "pairs_open": len(iface_sum.get("pairs_open") or ()),
            "pairs_connected": int(iface_sum.get("pairs_connected") or 0),
            "domains_open_total": sum(int(v) for v in domains_open.values()),
            "isolation_breaches": int(iface_sum.get("isolation_breaches") or 0),
            "router_passes": metrics.get("router_passes"),
            "router_stop": metrics.get("router_stop"),
            "deterministic": bool(metrics.get("deterministic")),
            "routed_board": str(routed_path),
            "seconds": round(time.monotonic() - t0, 2),
        }
    except (RouteCheckError, KiCadAdapterError, OSError, RuntimeError) as exc:
        return {
            "error": f"{type(exc).__name__}: {str(exc)[:240]}",
            "s6a_mode": s6a_mode,
            "s6a_applied": False,
            "coverage": 0.0,
            "unrouted": 999999,
            "drc_router_caused": 999,
            "drc_new_non_routing": 999,
            "sanitize_via_wipeout": False,
            "lint_raw_score": 0.0,
            "lint_critical": 999,
            "pairs_open": 999,
            "domains_open_total": 999,
            "isolation_breaches": 999,
            "deterministic": False,
            "seconds": round(time.monotonic() - t0, 2),
        }
