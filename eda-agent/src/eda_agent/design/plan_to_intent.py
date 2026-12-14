# SPDX-License-Identifier: MIT
"""Typed, schema-validated bridge from ``DesignPlan`` to ``design_intent.json`` and ``.kicad_pro`` rules.

Maps free-form ``DesignPlan.Part.role`` and ``DesignPlan.Net.role`` tags into the closed
``design_intent.schema.json`` enums and claim envelopes without emitting raw PCB coordinates
(Law P1), reducing ``intent_draft`` open questions by resolving multi-IC rail decaps,
converter power/control blocks, monotonic power/signal chains, and netclass rules directly
from the planner's electrical topology.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from eda_agent.units import MM_PER_MIL as MIL_TO_MM

from ..placer.intent import infer, model, validate
from ..placer.ir import Board, is_ground_net, is_power_net
from .plan import DesignPlan, Net, Part

_CONVERTER_TOPOLOGIES = frozenset({
    "buck", "boost", "buck_boost", "sepic", "flyback", "forward", "cuk", "smps", "switching_regulator",
})
_LDO_TOPOLOGIES = frozenset({"ldo", "linear_regulator", "linear"})

# Explicit mapping from DesignPlan free-form part roles -> closed design_intent.schema.json role enum.
PART_ROLE_MAP: dict[str, str] = {
    "converter_ic": "converter_ic",
    "buck_ic": "converter_ic",
    "boost_ic": "converter_ic",
    "switcher": "converter_ic",
    "smps_ic": "converter_ic",
    "controller": "converter_ic",
    "ldo": "linear_regulator",
    "linear_regulator": "linear_regulator",
    "regulator": "linear_regulator",
    "power_switch": "power_switch",
    "inductor": "converter_inductor",
    "converter_inductor": "converter_inductor",
    "l_sw": "converter_inductor",
    "sw_inductor": "converter_inductor",
    "choke": "converter_inductor",
    "catch_diode": "converter_diode",
    "freewheel_diode": "converter_diode",
    "converter_diode": "converter_diode",
    "cin": "regulator_input_cap",
    "cin_bulk": "regulator_input_cap",
    "cin_hf": "regulator_input_cap",
    "input_cap": "regulator_input_cap",
    "regulator_input_cap": "regulator_input_cap",
    "cout": "regulator_output_cap",
    "cout_bulk": "regulator_output_cap",
    "cout_hf": "regulator_output_cap",
    "output_cap": "regulator_output_cap",
    "regulator_output_cap": "regulator_output_cap",
    "rfb": "converter_control",
    "rfb_top": "converter_control",
    "rfb_bot": "converter_control",
    "cff": "converter_control",
    "cboot": "converter_control",
    "boot_cap": "converter_control",
    "comp": "converter_control",
    "comp_r": "converter_control",
    "comp_c": "converter_control",
    "css": "converter_control",
    "soft_start": "converter_control",
    "rt": "converter_control",
    "en_pullup": "converter_control",
    "en_divider": "converter_control",
    "converter_control": "converter_control",
    "vin_conn": "connector",
    "vout_conn": "connector",
    "conn": "connector",
    "connector": "connector",
    "usb_conn": "connector",
    "rf_conn": "connector",
    "sma": "connector",
    "header": "connector",
    "decap": "decap",
    "bypass": "decap",
    "bypass_cap": "decap",
    "decoupling": "decap",
    "decoupling_cap": "decap",
    "bulk": "bulk_cap",
    "bulk_cap": "bulk_cap",
    "pin_cap": "pin_cap",
    "coupling_cap": "coupling_cap",
    "ac_cap": "coupling_cap",
    "crystal": "crystal",
    "xtal": "crystal",
    "oscillator": "oscillator",
    "xo": "oscillator",
    "tcxo": "oscillator",
    "cload": "crystal_load_cap",
    "xtal_cap": "crystal_load_cap",
    "crystal_load_cap": "crystal_load_cap",
    "crystal_aux": "crystal_aux",
    "esd": "esd",
    "tvs": "esd",
    "protection": "esd",
    "series": "series_resistor",
    "series_r": "series_resistor",
    "series_resistor": "series_resistor",
    "pullup": "pull_up",
    "pull_up": "pull_up",
    "pulldown": "pull_down",
    "pull_down": "pull_down",
    "termination": "termination",
    "term_r": "termination",
    "bias_resistor": "bias_resistor",
    "divider_resistor": "divider_resistor",
    "led": "led",
    "led_r": "led_resistor",
    "led_resistor": "led_resistor",
    "ferrite": "rail_filter",
    "cmc": "rail_filter",
    "rail_filter": "rail_filter",
    "signal_passive": "signal_passive",
    "transistor": "transistor",
    "mosfet": "transistor",
    "fet": "transistor",
    "diode": "diode",
    "switch": "switch",
    "button": "switch",
    "jumper": "jumper",
    "test_point": "test_point",
    "tp": "test_point",
    "mechanical": "mechanical",
    "mounting_hole": "mechanical",
    "fiducial": "mechanical",
    "battery": "battery",
}

NET_ROLE_TO_CLASS: dict[str, str] = {
    "switch": "SW_NODE",
    "sw": "SW_NODE",
    "sw_node": "SW_NODE",
    "feedback": "SENSITIVE_ANALOG",
    "analog_sensitive": "SENSITIVE_ANALOG",
    "sensitive_analog": "SENSITIVE_ANALOG",
    "analog": "SENSITIVE_ANALOG",
    "high_current": "POWER_HIGH_CURRENT",
    "power_high_current": "POWER_HIGH_CURRENT",
    "differential": "DIFF_PAIR",
    "diff_pair": "DIFF_PAIR",
    "high_speed": "HIGH_SPEED",
    "clock": "CLOCK",
    "rf": "RF",
    "control": "GENERAL",
    "general": "GENERAL",
}

_VALID_ROLES = frozenset(json.loads(model.SCHEMA_FILE.read_text(encoding="utf-8"))["$defs"]["role"]["enum"])
_DIFF_POS_RE = re.compile(r"^(.+?)(?:_?P|\+|_?DP|_?POS)$", re.IGNORECASE)
_DIFF_NEG_RE = re.compile(r"^(.+?)(?:_?N|-|_?DM|_?DN|_?NEG)$", re.IGNORECASE)


def _prefix(refdes: str) -> str:
    m = re.match(r"^([A-Z]+)", refdes.upper())
    return m.group(1) if m else ""


def map_part_role(part: Part, topology: str | None = None) -> tuple[str, float]:
    """Map a ``DesignPlan.Part`` to ``(schema_role, confidence)``."""
    topo = (topology or "").strip().lower()
    raw = (part.role or "").strip().lower()
    if raw:
        if raw == "ic":
            if topo in _CONVERTER_TOPOLOGIES:
                return "converter_ic", 0.95
            if topo in _LDO_TOPOLOGIES:
                return "linear_regulator", 0.95
            return "ic", 0.95
        if raw in ("diode", "schottky") and topo in _CONVERTER_TOPOLOGIES:
            return "converter_diode", 0.95
        if raw in ("mosfet", "fet", "q_hs", "q_ls") and topo in _CONVERTER_TOPOLOGIES:
            return "power_switch", 0.95
        if raw in PART_ROLE_MAP:
            return PART_ROLE_MAP[raw], 0.95
        if raw in _VALID_ROLES:
            return raw, 0.95

    # Conservative fallback from refdes prefix when role is omitted.
    pfx = _prefix(part.refdes)
    if pfx in ("U", "IC"):
        if topo in _CONVERTER_TOPOLOGIES:
            return "converter_ic", 0.85
        if topo in _LDO_TOPOLOGIES:
            return "linear_regulator", 0.85
        return "ic", 0.85
    if pfx in ("J", "P", "CN", "CON", "X"):
        return "connector", 0.85
    if pfx in ("L",):
        return ("converter_inductor", 0.85) if topo in _CONVERTER_TOPOLOGIES else ("rail_filter", 0.80)
    if pfx in ("FB",):
        return "rail_filter", 0.85
    if pfx in ("Y", "XTAL"):
        return "crystal", 0.85
    if pfx in ("D",):
        return ("converter_diode", 0.80) if topo in _CONVERTER_TOPOLOGIES else ("diode", 0.80)
    if pfx in ("LED",):
        return "led", 0.85
    if pfx in ("Q",):
        return "transistor", 0.85
    if pfx in ("SW", "S"):
        return "switch", 0.85
    if pfx in ("TP",):
        return "test_point", 0.85
    if pfx in ("H", "MH", "FID"):
        return "mechanical", 0.85
    if pfx in ("R", "C"):
        return "signal_passive", 0.70
    return "unknown", 0.50


def _plan_sha256(plan: DesignPlan) -> str:
    payload = plan.model_dump_json(exclude_none=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _dedup_parts(plan: DesignPlan) -> list[Part]:
    """Collapse multi-unit DesignPlan parts into one entry per refdes (deterministic order)."""
    by_ref: dict[str, Part] = {}
    for p in plan.parts:
        if p.refdes not in by_ref or by_ref[p.refdes].role is None and p.role is not None:
            by_ref[p.refdes] = p
    return [by_ref[r] for r in sorted(by_ref, key=model.natural_key)]


def design_plan_to_intent(
    plan: DesignPlan,
    board: Board | None = None,
    *,
    board_name: str | None = None,
    board_sha256: str | None = None,
    merge_with_draft: bool = True,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Convert a validated ``DesignPlan`` into a schema-valid ``design_intent`` dict.

    When ``board`` is supplied and ``merge_with_draft=True``, starts from
    ``infer.draft(board)`` and overlays the planner's higher-authority schematic claims,
    pruning settled draft questions so the LLM/user only sees genuinely open items.
    """
    topo = (plan.topology or "main").strip().lower()
    src_ref = f"design_plan:{topo}"
    parts_list = _dedup_parts(plan)
    part_by_ref = {p.refdes: p for p in parts_list}

    # Build net connectivity maps from DesignPlan
    net_by_name: dict[str, Net] = {n.name: n for n in plan.nets}
    part_nets: dict[str, list[str]] = defaultdict(list)
    net_parts: dict[str, list[str]] = defaultdict(list)
    net_pins_by_part: dict[tuple[str, str], list[str]] = defaultdict(list)
    for net in plan.nets:
        for pr in net.pins:
            if net.name not in part_nets[pr.refdes]:
                part_nets[pr.refdes].append(net.name)
            if pr.refdes not in net_parts[net.name]:
                net_parts[net.name].append(pr.refdes)
            net_pins_by_part[(pr.refdes, net.name)].append(pr.pin)

    def _is_gnd(n_name: str) -> bool:
        net = net_by_name.get(n_name)
        return bool((net and net.is_ground) or is_ground_net(n_name))

    def _is_pwr(n_name: str) -> bool:
        net = net_by_name.get(n_name)
        return bool((net and net.is_power) or is_power_net(n_name))

    # Start from draft if board supplied, else fresh intent envelope
    if board is not None and merge_with_draft:
        intent = infer.draft(board)
    else:
        b_name = board_name or (board.name if board is not None else f"{topo}_design")
        b_sha = (
            board_sha256
            or ((board.source or {}).get("sha256") if board is not None else None)
            or _plan_sha256(plan)
        )
        intent = {
            "schema": "electronics-ai/design_intent",
            "schema_version": 1,
            "board": {"name": b_name, "sha256": b_sha},
            "parts": {},
            "nets": {},
            "diff_pairs": [],
            "blocks": [],
            "questions": [],
        }

    board_refs = {fp.ref for fp in board.footprints} if board is not None else None
    board_net_names = {n.name for n in board.nets} if board is not None else None

    # 1. Roles
    mapped_roles: dict[str, str] = {}
    for p in parts_list:
        if board_refs is not None and p.refdes not in board_refs:
            continue
        role, conf = map_part_role(p, plan.topology)
        # Refine capacitor role when connected between power rail and GND without explicit tag
        if role == "signal_passive" and _prefix(p.refdes) == "C":
            p_nets = part_nets.get(p.refdes, [])
            if any(_is_gnd(n) for n in p_nets) and any(_is_pwr(n) and not _is_gnd(n) for n in p_nets):
                role, conf = "decap", 0.92
        mapped_roles[p.refdes] = role
        entry = dict(intent.setdefault("parts", {}).get(p.refdes) or {})
        entry["role"] = model.claim(role, "schematic", conf, ref=src_ref, confirmed=confirmed)
        intent["parts"][p.refdes] = entry

    # Index anchor ICs, crystals, connectors by zone/sheet for deterministic target resolution
    ic_roles = frozenset({"converter_ic", "linear_regulator", "ic"})
    converter_ics = [r for r, rl in mapped_roles.items() if rl in ("converter_ic", "linear_regulator")]
    all_ics = [r for r, rl in mapped_roles.items() if rl in ic_roles]
    crystals = [r for r, rl in mapped_roles.items() if rl == "crystal"]
    connectors = [r for r, rl in mapped_roles.items() if rl == "connector"]

    def _pick_target(ref: str, candidates: list[str], preferred_nets: list[str]) -> tuple[str | None, str, list[str]] | None:
        if not candidates:
            return None
        p = part_by_ref[ref]
        # Score candidates: shared non-GND net > same zone > same sheet
        scored: list[tuple[int, int, int, list, str, str]] = []
        for cand in candidates:
            if cand == ref:
                continue
            shared = [n for n in preferred_nets if cand in net_parts.get(n, ())]
            same_zone = 0 if (p.zone and part_by_ref[cand].zone == p.zone) else 1
            same_sheet = 0 if (part_by_ref[cand].sheet == p.sheet) else 1
            if shared:
                scored.append((0, same_zone, same_sheet, model.natural_key(cand), cand, shared[0]))
            elif same_zone == 0 and preferred_nets:
                scored.append((1, same_zone, same_sheet, model.natural_key(cand), cand, preferred_nets[0]))
        if not scored:
            return None
        scored.sort()
        best_tier = scored[0][:3]
        tied = [row for row in scored if row[:3] == best_tier]
        if len(tied) > 1:
            # Ambiguous multi-IC tie on the same rail/zone/sheet: do NOT arbitrarily lock to U1 at 0.95!
            return None, scored[0][5], [row[4] for row in tied]
        return scored[0][4], scored[0][5], []

    # 2. Targets (resolving multi-IC ambiguity via zone/sheet/topology!)
    conv_passives = frozenset({
        "converter_inductor", "converter_diode", "converter_control",
        "regulator_input_cap", "regulator_output_cap",
    })
    for ref, role in sorted(mapped_roles.items(), key=lambda kv: model.natural_key(kv[0])):
        non_gnd = [n for n in part_nets.get(ref, []) if not _is_gnd(n)]
        if board_net_names is not None:
            non_gnd = [n for n in non_gnd if n in board_net_names]
        picked: tuple[str | None, str, list[str]] | None = None
        if role in conv_passives:
            picked = _pick_target(ref, converter_ics or all_ics, non_gnd)
        elif role in ("decap", "pin_cap"):
            pwr_nets = [n for n in non_gnd if _is_pwr(n)] or non_gnd
            picked = _pick_target(ref, all_ics, pwr_nets)
        elif role == "crystal_load_cap":
            picked = _pick_target(ref, crystals, non_gnd)
        elif role == "esd":
            picked = _pick_target(ref, connectors, non_gnd)
        if picked is not None:
            t_ref, t_net, tied_cands = picked
            if t_ref is not None:
                t_val: dict[str, Any] = {"ref": t_ref, "net": t_net}
                intent["parts"][ref]["target"] = model.claim(
                    t_val, "schematic", 0.95, ref=src_ref, confirmed=confirmed,
                )
            elif tied_cands:
                intent["parts"][ref]["target"] = model.claim(
                    {"ref": None, "net": t_net, "candidates": tied_cands},
                    "schematic",
                    0.35,
                    ref=f"{src_ref}: ambiguous shared rail across {', '.join(tied_cands)}",
                    confirmed=False,
                )

    # 3. Nets (class + rail)
    nets_dict = intent.setdefault("nets", {})
    diff_candidates: list[str] = []
    for net in sorted(plan.nets, key=lambda n: n.name):
        if board_net_names is not None and net.name not in board_net_names:
            continue
        n_entry = dict(nets_dict.get(net.name) or {})
        rail_kind = "ground" if _is_gnd(net.name) else ("power" if _is_pwr(net.name) else "signal")
        n_entry["rail"] = model.claim(rail_kind, "schematic", 0.95, ref=src_ref, confirmed=confirmed)
        raw_role = (net.role or "").strip().lower()
        if raw_role in NET_ROLE_TO_CLASS:
            n_cls = NET_ROLE_TO_CLASS[raw_role]
            n_entry["class"] = model.claim(n_cls, "schematic", 0.95, ref=src_ref, confirmed=confirmed)
            if n_cls == "DIFF_PAIR":
                diff_candidates.append(net.name)
        nets_dict[net.name] = n_entry

    # 4. Differential pairs from Net.role == "differential"
    existing_pairs = {
        (c["value"]["positive"], c["value"]["negative"])
        for c in intent.get("diff_pairs") or ()
        if isinstance(c, dict) and isinstance(c.get("value"), dict)
    }
    pos_by_stem: dict[str, str] = {}
    neg_by_stem: dict[str, str] = {}
    for nname in diff_candidates:
        mp = _DIFF_POS_RE.match(nname)
        mn = _DIFF_NEG_RE.match(nname)
        if mp:
            pos_by_stem[mp.group(1).upper()] = nname
        elif mn:
            neg_by_stem[mn.group(1).upper()] = nname
    for stem in sorted(set(pos_by_stem) & set(neg_by_stem)):
        pair = (pos_by_stem[stem], neg_by_stem[stem])
        if pair not in existing_pairs:
            kind = "usb" if "USB" in stem else ("lvds" if "LVDS" in stem else ("can" if "CAN" in stem else "other"))
            intent.setdefault("diff_pairs", []).append(
                model.claim({"positive": pair[0], "negative": pair[1], "kind": kind},
                            "schematic", 0.95, ref=src_ref, confirmed=confirmed)
            )
            existing_pairs.add(pair)

    # 5. Functional blocks & monotonic power/signal chains
    blocks = intent.setdefault("blocks", [])
    existing_block_names = {c["value"]["name"] for c in blocks if isinstance(c, dict) and isinstance(c.get("value"), dict)}
    chains = intent.setdefault("chains", [])
    existing_chain_names = {c["value"]["name"] for c in chains if isinstance(c, dict) and isinstance(c.get("value"), dict)}
    matched_pairs = intent.setdefault("matched_pairs", [])
    existing_mp_keys = {
        tuple(sorted((c["value"]["ref_a"], c["value"]["ref_b"])))
        for c in matched_pairs if isinstance(c, dict) and isinstance(c.get("value"), dict)
    }
    custom_reps = intent.setdefault("custom_repulsions", [])

    # Converter / LDO blocks + ordered power chain
    for ic_ref in sorted(converter_ics, key=model.natural_key):
        ic_role = mapped_roles[ic_ref]
        ic_zone = part_by_ref[ic_ref].zone
        members = [ic_ref]
        by_sub: dict[str, list[str]] = defaultdict(list)
        for ref, role in sorted(mapped_roles.items(), key=lambda kv: model.natural_key(kv[0])):
            if ref == ic_ref:
                continue
            tgt = ((intent["parts"][ref].get("target") or {}).get("value") or {}).get("ref")
            same_z = ic_zone is not None and part_by_ref[ref].zone == ic_zone
            if tgt == ic_ref or (same_z and role in conv_passives):
                members.append(ref)
                by_sub[role].append(ref)
        b_kind = "converter" if ic_role == "converter_ic" else "linear_regulator"
        b_name = f"plan_{b_kind}_{ic_ref}"
        if len(members) >= 2 and b_name not in existing_block_names:
            blocks.append(model.claim(
                {"name": b_name, "kind": b_kind, "anchor": ic_ref, "members": sorted(set(members), key=model.natural_key)},
                "schematic", 0.95, ref=src_ref, confirmed=confirmed,
            ))
            existing_block_names.add(b_name)
        # Power chain: [vin_conn?, cin, ic, inductor?, cout, vout_conn?]
        vin_c = [p.refdes for p in parts_list if (p.role or "").lower() == "vin_conn" and p.refdes in mapped_roles]
        vout_c = [p.refdes for p in parts_list if (p.role or "").lower() == "vout_conn" and p.refdes in mapped_roles]
        seq: list[str] = []
        for grp in (vin_c[:1], by_sub.get("regulator_input_cap", [])[:1], [ic_ref],
                    by_sub.get("converter_inductor", [])[:1], by_sub.get("regulator_output_cap", [])[:1], vout_c[:1]):
            for r in grp:
                if r not in seq:
                    seq.append(r)
        c_name = f"plan_power_flow_{ic_ref}"
        if len(seq) >= 3 and c_name not in existing_chain_names:
            chains.append(model.claim(
                {"name": c_name, "refs": seq, "kind": "power_flow", "weight": 3.0},
                "schematic", 0.95, ref=src_ref, confirmed=confirmed,
            ))
            existing_chain_names.add(c_name)
        # Keep sensitive FB control passives away from switching inductor
        inds = by_sub.get("converter_inductor", [])
        fbs = [r for r in by_sub.get("converter_control", [])
               if (part_by_ref[r].role or "").lower() in ("rfb_top", "rfb_bot", "rfb", "cff", "comp", "comp_r", "comp_c")]
        if inds and fbs:
            custom_reps.append(model.claim(
                {"refs_a": sorted(fbs, key=model.natural_key), "refs_b": sorted(inds, key=model.natural_key),
                 "min_mm": 3.0, "weight": 6.0, "reason": "feedback divider/comp kept away from switching inductor"},
                "schematic", 0.95, ref=src_ref, confirmed=confirmed,
            ))

    # Crystal blocks + matched load-cap pairs
    for xtal_ref in sorted(crystals, key=model.natural_key):
        load_caps = [
            ref for ref, rl in sorted(mapped_roles.items(), key=lambda kv: model.natural_key(kv[0]))
            if rl == "crystal_load_cap"
            and ((intent["parts"][ref].get("target") or {}).get("value") or {}).get("ref") == xtal_ref
        ]
        if len(load_caps) == 2:
            key = tuple(sorted(load_caps))
            if key not in existing_mp_keys:
                matched_pairs.append(model.claim(
                    {"name": f"plan_xtal_caps_{xtal_ref}", "ref_a": key[0], "ref_b": key[1],
                     "anchor": xtal_ref, "max_sep_mm": 4.0, "weight": 3.0},
                    "schematic", 0.95, ref=src_ref, confirmed=confirmed,
                ))
                existing_mp_keys.add(key)

    # 6. Prune draft open questions that are now settled by DesignPlan (confidence >= UNCERTAIN_CONFIDENCE)
    kept_questions: list[dict] = []
    for q in intent.get("questions") or ():
        q_ref = q.get("ref")
        q_kind = q.get("about") or q.get("kind") or ""
        if q_ref and q_ref in intent["parts"]:
            p_claims = intent["parts"][q_ref]
            if "target" in q_kind and p_claims.get("target") and not model.is_uncertain(p_claims["target"]):
                continue
            if "role" in q_kind and p_claims.get("role") and not model.is_uncertain(p_claims["role"]):
                continue
        kept_questions.append(q)
    intent["questions"] = kept_questions

    # Drop empty optional arrays to keep JSON concise & canonical
    for opt_key in ("chains", "matched_pairs", "custom_repulsions"):
        if not intent.get(opt_key):
            intent.pop(opt_key, None)

    intent = model.canonical(intent)
    if board is not None:
        res = validate.validate(intent, board)
        if not res["valid"]:
            raise ValueError(f"Generated design_intent failed schema validation: {res['errors']}")
    else:
        schema_errs = [
            f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}"
            for e in sorted(validate._validator().iter_errors(intent), key=lambda e: list(map(str, e.absolute_path)))
        ]
        if schema_errs:
            raise ValueError(f"Generated design_intent failed schema validation: {schema_errs}")
    return intent


def design_plan_to_kicad_pro_rules(plan: DesignPlan) -> dict[str, Any]:
    """Translate ``DesignPlan.design_rules`` and ``Net.role`` into KiCad 10 ``.kicad_pro`` netclass settings.

    Returns ``{"classes": [...], "netclass_patterns": [...], "dru_rules": [...]}`` in millimetres.
    """
    # Defaults matching standard 4-mil/6-mil fab capability
    role_defaults: dict[str, dict[str, float]] = {
        "SW_NODE": {"track_width": 0.50, "clearance": 0.25, "via_diameter": 0.60, "via_drill": 0.30},
        "POWER_HIGH_CURRENT": {"track_width": 0.60, "clearance": 0.25, "via_diameter": 0.60, "via_drill": 0.30},
        "DIFF_PAIR": {"track_width": 0.20, "clearance": 0.20, "via_diameter": 0.50, "via_drill": 0.25},
        "CLOCK": {"track_width": 0.20, "clearance": 0.20, "via_diameter": 0.50, "via_drill": 0.25},
        "SENSITIVE_ANALOG": {"track_width": 0.20, "clearance": 0.25, "via_diameter": 0.50, "via_drill": 0.25},
        "RF": {"track_width": 0.35, "clearance": 0.25, "via_diameter": 0.50, "via_drill": 0.25},
    }

    classes_by_name: dict[str, dict[str, Any]] = {}
    patterns: list[dict[str, str]] = []
    dru_rules: list[str] = []

    def _ensure_class(name: str, defaults: dict[str, float] | None = None) -> dict[str, Any]:
        if name not in classes_by_name:
            d = defaults or {"track_width": 0.20, "clearance": 0.20, "via_diameter": 0.50, "via_drill": 0.25}
            classes_by_name[name] = {
                "name": name,
                "clearance": round(float(d["clearance"]), 4),
                "track_width": round(float(d["track_width"]), 4),
                "via_diameter": round(float(d["via_diameter"]), 4),
                "via_drill": round(float(d["via_drill"]), 4),
                "diff_pair_width": round(float(d["track_width"]), 4),
                "diff_pair_gap": round(float(d["clearance"]), 4),
                "priority": 10,
            }
        return classes_by_name[name]

    # 1. Net.role -> Netclasses
    net_to_class: dict[str, str] = {}
    for net in sorted(plan.nets, key=lambda n: n.name):
        cls = NET_ROLE_TO_CLASS.get((net.role or "").strip().lower())
        if cls and cls in role_defaults:
            _ensure_class(cls, role_defaults[cls])
            net_to_class[net.name] = cls

    # 2. Typed & legacy DesignRuleDelta overrides (mils -> mm)
    for idx, rule in enumerate(plan.design_rules):
        rtype = (rule.rule_type or rule.rule_kind or "").strip().lower()
        if rtype == "width":
            w_mils = rule.preferred_width_mils or rule.min_width_mils
            if w_mils is None and "min_width_mm" in rule.parameters:
                w_mm = float(rule.parameters["min_width_mm"])
            elif w_mils is not None:
                w_mm = round(float(w_mils) * MIL_TO_MM, 4)
            else:
                continue
            target_net = rule.net or (rule.scope if rule.scope and rule.scope.lower() != "all" else None)
            if target_net:
                cls_name = net_to_class.get(target_net) or f"RULE_{re.sub(r'[^A-Za-z0-9_]', '_', target_net)}"
                entry = _ensure_class(cls_name)
                entry["track_width"] = max(entry["track_width"], w_mm)
                net_to_class[target_net] = cls_name
            else:
                entry = _ensure_class("Default")
                entry["track_width"] = max(entry["track_width"], w_mm)
        elif rtype == "clearance":
            if rule.gap_mils is not None:
                gap_mm = round(float(rule.gap_mils) * MIL_TO_MM, 4)
            elif "clearance_mm" in rule.parameters:
                gap_mm = float(rule.parameters["clearance_mm"])
            else:
                continue
            if rule.from_net and rule.to_net:
                dru_rules.append(
                    f'(rule "plan_clr_{idx}_{rule.from_net}_{rule.to_net}"\n'
                    f'  (constraint clearance (min {gap_mm:.4f}mm))\n'
                    f'  (condition "A.NetName == \'{rule.from_net}\' && B.NetName == \'{rule.to_net}\'"))'
                )
            elif rule.net or (rule.scope and rule.scope.lower() != "all"):
                target_net = rule.net or rule.scope or ""
                cls_name = net_to_class.get(target_net) or f"RULE_{re.sub(r'[^A-Za-z0-9_]', '_', target_net)}"
                entry = _ensure_class(cls_name)
                entry["clearance"] = max(entry["clearance"], gap_mm)
                net_to_class[target_net] = cls_name
            else:
                entry = _ensure_class("Default")
                entry["clearance"] = max(entry["clearance"], gap_mm)

    for net_name, cls_name in sorted(net_to_class.items()):
        patterns.append({"pattern": net_name, "netclass": cls_name})

    ordered_classes = [classes_by_name[k] for k in sorted(classes_by_name)]
    return {
        "classes": ordered_classes,
        "netclass_patterns": patterns,
        "dru_rules": dru_rules,
    }


def apply_rules_to_kicad_pro(pro_path: str | Path, plan: DesignPlan) -> dict[str, Any]:
    """Merge ``DesignPlan`` netclasses into a KiCad 10 ``.kicad_pro`` JSON file (non-destructive)."""
    p = Path(pro_path)
    data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    ns = data.setdefault("net_settings", {})
    existing_classes = {c["name"]: c for c in (ns.get("classes") or ()) if isinstance(c, dict) and "name" in c}
    generated = design_plan_to_kicad_pro_rules(plan)
    for cls in generated["classes"]:
        if cls["name"] in existing_classes:
            existing_classes[cls["name"]].update(cls)
        else:
            existing_classes[cls["name"]] = cls
    ns["classes"] = [existing_classes[k] for k in sorted(existing_classes)]
    existing_pats = {
        (row.get("pattern"), row.get("netclass"))
        for row in (ns.get("netclass_patterns") or ())
        if isinstance(row, dict)
    }
    pats = list(ns.get("netclass_patterns") or ())
    for row in generated["netclass_patterns"]:
        key = (row["pattern"], row["netclass"])
        if key not in existing_pats:
            pats.append(row)
            existing_pats.add(key)
    ns["netclass_patterns"] = pats
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return generated
