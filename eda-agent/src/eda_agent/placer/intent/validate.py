# SPDX-License-Identifier: MIT
"""``placer__intent_validate``: schema, references and sources of an intent against its board.

Errors make the intent unusable (the engine refuses it).  Warnings are
reported but do not block: a part without a claim falls back to the draft, a
board hash mismatch means the intent was written for another revision of the
file (still usable if every reference resolves, as when only copper moved).
"""

from __future__ import annotations

import json
import math
from functools import cache

import jsonschema

from ..ir import Board
from . import infer, model


@cache
def _validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(json.loads(model.SCHEMA_FILE.read_text(encoding="utf-8")))


def validate(intent: dict, board: Board) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    if (board.source.get("format") == "altium_saved_intent" and board.footprints
            and not any(pad.net for fp in board.footprints for pad in fp.pads)):
        errors.append("native Altium snapshot has no decoded component-pad net connections")
    for err in sorted(_validator().iter_errors(intent), key=lambda e: list(map(str, e.absolute_path))):
        where = "/".join(map(str, err.absolute_path)) or "(root)"
        errors.append(f"schema {where}: {err.message}")
    if errors:
        return {"valid": False, "errors": errors, "warnings": warnings}

    fps = {fp.ref: fp for fp in board.footprints}
    nets = {n.name for n in board.nets} | {p.net for fp in board.footprints for p in fp.pads if p.net}
    if intent["board"]["sha256"] != board.source.get("sha256"):
        warnings.append("board sha256 differs from the intent's: written for another revision of the file")
    roles = {ref: part["role"]["value"] for ref, part in intent["parts"].items()}
    regions = {area["uuid"]: area for area in board.rule_areas}
    layer_names = {layer.name: layer.canonical for layer in board.copper_layers}
    for ref, constraint in intent.get("mechanical", {}).items():
        value = constraint["value"]
        access = value.get("access")
        if access:
            coordinates = (access["entry_mm"] + access["exit_mm"] + [access["width_mm"], access.get("max_overhang_mm", 0)]
                           if access["kind"] == "planar" else access["center_mm"] + [access["diameter_mm"]])
            if not all(math.isfinite(number) for number in coordinates):
                errors.append(f"mechanical/{ref}: mating envelope requires finite dimensions")
            if access["kind"] == "planar" and access["entry_mm"] == access["exit_mm"]:
                errors.append(f"mechanical/{ref}: mating envelope entry and exit must differ")
        if ref not in fps:
            errors.append(f"mechanical/{ref}: no such footprint")
        if not model.is_hard(constraint) or constraint["source"].get("kind") not in ("board", "user", "datasheet"):
            errors.append(f"mechanical/{ref}: requires confirmed or high-confidence mechanical evidence")
        if value["mode"] == "region":
            region = regions.get(value["region"])
            if not region or region["keepout"].get("footprints"):
                errors.append(f"mechanical/{ref}: region must be an existing rule area that allows footprints")
            elif ref in fps and not any(layer_names.get(layer, layer) == f"{fps[ref].side}.Cu" for layer in region["layers"]):
                errors.append(f"mechanical/{ref}: region does not cover the footprint side")
    for ref, part in intent["parts"].items():
        if ref not in fps:
            errors.append(f"parts/{ref}: no such reference on the board")
            continue
        target = part.get("target")
        if not target:
            if part["role"]["value"] in ("decap", "crystal_load_cap", "esd", "converter_inductor") \
                    and not model.is_uncertain(part["role"]):
                warnings.append(f"parts/{ref}: role {part['role']['value']} without a target")
            continue
        tv = target["value"]
        tref = tv.get("ref")
        for cand in ([tref] if tref else []) + list(tv.get("candidates", [])):
            if cand not in fps:
                errors.append(f"parts/{ref}/target: {cand} is not on the board")
        if tref and tref in fps:
            allowed = model.TARGET_ROLES.get(part["role"]["value"])
            if allowed and roles.get(tref) and roles[tref] not in allowed:
                errors.append(f"parts/{ref}/target: {tref} has role {roles[tref]}, "
                              f"a {part['role']['value']} serves {' or '.join(allowed)}")
            pads = {str(p.number) for p in fps[tref].pads}
            for pin in tv.get("pins", []):
                if pin not in pads:
                    errors.append(f"parts/{ref}/target: {tref} has no pin {pin}")
        net = tv.get("net")
        if net and net not in nets:
            errors.append(f"parts/{ref}/target: no net {net}")
        elif net and not any(p.net == net for p in fps[ref].pads):
            errors.append(f"parts/{ref}/target: {ref} has no pad on {net}")
    for net in intent.get("nets", {}):
        if net not in nets:
            errors.append(f"nets/{net}: no such net")
    for pair in intent.get("diff_pairs", []):
        for key in ("positive", "negative"):
            if pair["value"][key] not in nets:
                errors.append(f"diff_pairs: no net {pair['value'][key]}")
    for block in intent.get("blocks", []):
        for m in block["value"]["members"]:
            if m not in fps:
                errors.append(f"blocks/{block['value']['name']}: {m} is not on the board")
    for ref in intent.get("power_w", {}):
        if ref not in fps:
            errors.append(f"power_w/{ref}: no such reference")

    # Bounded Freedom & general geometric intent fail-fast validation (< 10 ms)
    valid_layers = {cl.name for cl in board.copper_layers} | {cl.canonical for cl in board.copper_layers}
    plane_roles = {
        layer_names.get(r.layer, r.layer): set(r.nets) | ({r.net} if r.net else set())
        for r in board.stackup.roles
        if r.role == "plane"
    }
    min_track_w = float(board.rules.get("min_track_width") or 0.0)
    for idx, item in enumerate(intent.get("custom_repulsions", [])):
        val = item["value"]
        ra, rb = set(val["refs_a"]), set(val["refs_b"])
        for r in sorted(ra | rb):
            if r not in fps:
                errors.append(f"custom_repulsions/{idx}: {r} is not on the board")
        if ra & rb:
            errors.append(f"custom_repulsions/{idx}: refs_a and refs_b overlap on {sorted(ra & rb)}")
    for idx, item in enumerate(intent.get("custom_affinities", [])):
        val = item["value"]
        ra, rb = set(val["refs_a"]), set(val["refs_b"])
        for r in sorted(ra | rb):
            if r not in fps:
                errors.append(f"custom_affinities/{idx}: {r} is not on the board")
        if ra & rb:
            errors.append(f"custom_affinities/{idx}: refs_a and refs_b overlap on {sorted(ra & rb)}")
    for idx, item in enumerate(intent.get("net_layer_rules", [])):
        val = item["value"]
        nname = val["net"]
        if nname not in nets:
            errors.append(f"net_layer_rules/{idx}: no such net {nname}")
            continue
        allowed_raw = list(val["allowed_layers"])
        bad_layers = [lyr for lyr in allowed_raw if lyr not in valid_layers]
        if bad_layers:
            errors.append(f"net_layer_rules/{nname}: unknown copper layer(s) {bad_layers}")
            continue
        allowed_canons = {layer_names.get(lyr, lyr) for lyr in allowed_raw}
        for fp in board.footprints:
            for pad in fp.pads:
                if pad.net != nname or pad.kind != "smd":
                    continue
                pad_canons = {layer_names.get(lyr, lyr) for lyr in pad.layers}
                if not (pad_canons <= allowed_canons):
                    errors.append(
                        f"net_layer_rules/{nname}: allowed_layers {sorted(allowed_canons)} "
                        f"excludes SMD pad {fp.ref}.{pad.number} on {sorted(pad_canons)}"
                    )
                    break
        for lyr_c in sorted(allowed_canons):
            owners = plane_roles.get(lyr_c)
            if owners and nname not in owners:
                errors.append(
                    f"net_layer_rules/{nname}: layer {lyr_c} is a dedicated plane for {sorted(owners)}"
                )
        mw = val.get("min_width_mm")
        if mw is not None and min_track_w > 0.0 and float(mw) + 1e-6 < min_track_w:
            errors.append(
                f"net_layer_rules/{nname}: min_width_mm {mw} is below board min_track_width {min_track_w}"
            )
    for idx, item in enumerate(intent.get("waivers", [])):
        val = item["value"]
        rule = val["rule"]
        if rule not in model.WAIVABLE_RULES:
            errors.append(
                f"waivers/{idx}: rule '{rule}' is non-waivable; only {sorted(model.WAIVABLE_RULES)} may be waived"
            )
        src_kind = (item.get("source") or {}).get("kind")
        if not item.get("confirmed_by_user") and src_kind not in model.WAIVER_ALLOWED_SOURCES:
            errors.append(
                f"waivers/{idx}: rule '{rule}' requires confirmed_by_user=true or source in "
                f"{sorted(model.WAIVER_ALLOWED_SOURCES)} (bare '{src_kind}' self-waiver forbidden)"
            )
        if not model.is_hard(item):
            errors.append(f"waivers/{idx}: waiver for '{rule}' must be hard (confirmed or confidence >= 0.9)")
    seen_rail_refs: set[str] = set()
    preserved_mech = {
        r for r, c in intent.get("mechanical", {}).items()
        if (c.get("value") or {}).get("mode") == "preserve"
    }
    for idx, item in enumerate(intent.get("edge_rails", [])):
        val = item["value"]
        for r in val["refs"]:
            if r not in fps:
                errors.append(f"edge_rails/{val['name']}: {r} is not on the board")
            elif r in seen_rail_refs:
                errors.append(f"edge_rails/{val['name']}: duplicate footprint {r} across edge_rails")
            elif r in preserved_mech:
                errors.append(f"edge_rails/{val['name']}: {r} conflicts with mechanical preserve lock")
            elif fps[r].locked:
                errors.append(f"edge_rails/{val['name']}: {r} is locked in the board file and cannot be moved")
            seen_rail_refs.add(r)
    seen_arr_refs: set[str] = set()
    for idx, item in enumerate(intent.get("arrays", [])):
        val = item["value"]
        refs_main = list(val["refs"])
        paired = list(val.get("paired_refs") or [])
        if paired and len(paired) != len(refs_main):
            errors.append(f"arrays/{val['name']}: paired_refs length ({len(paired)}) must match refs ({len(refs_main)})")
        if val["kind"] == "grid" and val.get("rows") and val.get("cols") and (
            int(val["rows"]) * int(val["cols"]) < len(refs_main)
        ):
            errors.append(f"arrays/{val['name']}: rows*cols is smaller than len(refs)")
        for r in refs_main + paired:
            if r not in fps:
                errors.append(f"arrays/{val['name']}: {r} is not on the board")
            elif r in seen_arr_refs:
                errors.append(f"arrays/{val['name']}: duplicate footprint {r} across arrays")
            seen_arr_refs.add(r)
    for item in intent.get("chains", []):
        val = item["value"]
        for r in val["refs"]:
            if r not in fps:
                errors.append(f"chains/{val['name']}: {r} is not on the board")
    for idx, item in enumerate(intent.get("pin_affinities", [])):
        val = item["value"]
        pa = str(val.get("pin_a") or "")
        pb_s = str(val.get("pin_b") or "")
        if pa == pb_s:
            errors.append(f"pin_affinities/{idx}: pin_a and pin_b must differ ({pa})")
            continue
        for key, spec in (("pin_a", pa), ("pin_b", pb_s)):
            if "." not in spec:
                errors.append(f"pin_affinities/{idx}: {key} '{spec}' must have REF.PIN format")
                continue
            ref_p, pad_num = spec.split(".", 1)
            if ref_p not in fps:
                errors.append(f"pin_affinities/{idx}: {key} footprint '{ref_p}' is not on the board")
            else:
                pad_nums = {str(p.number) for p in fps[ref_p].pads}
                if pad_num not in pad_nums:
                    errors.append(f"pin_affinities/{idx}: {key} pad '{pad_num}' does not exist on {ref_p}")
    for item in intent.get("matched_pairs", []):
        val = item["value"]
        if val["ref_a"] == val["ref_b"]:
            errors.append(f"matched_pairs/{val['name']}: ref_a and ref_b must differ")
        for key in ("ref_a", "ref_b"):
            if val[key] not in fps:
                errors.append(f"matched_pairs/{val['name']}: {val[key]} is not on the board")
        anc = val.get("anchor")
        if anc and anc not in fps:
            errors.append(f"matched_pairs/{val['name']}: anchor {anc} is not on the board")
    for item in intent.get("height_zones", []):
        val = item["value"]
        if any(not (math.isfinite(pt[0]) and math.isfinite(pt[1])) for pt in val["polygon"]):
            errors.append(f"height_zones/{val['name']}: polygon coordinates must be finite")
    for item in intent.get("bus_groups", []):
        val = item["value"]
        for nname in val["nets"]:
            if nname not in nets:
                errors.append(f"bus_groups/{val['name']}: no such net {nname}")

    unclaimed = sorted(set(fps) - set(intent["parts"]), key=model.natural_key)
    if unclaimed:
        warnings.append(f"{len(unclaimed)} parts without a role claim (the draft's role applies): "
                        + " ".join(unclaimed[:20]) + (" ..." if len(unclaimed) > 20 else ""))

    claims = [p["role"] for p in intent["parts"].values()] + [p["target"] for p in intent["parts"].values()
                                                               if p.get("target")] + [
        p["height_mm"] for p in intent["parts"].values() if p.get("height_mm")
    ]
    claims += (
        intent.get("diff_pairs", [])
        + intent.get("blocks", [])
        + list(intent.get("mechanical", {}).values())
        + intent.get("custom_repulsions", [])
        + intent.get("custom_affinities", [])
        + intent.get("pin_affinities", [])
        + intent.get("net_layer_rules", [])
        + intent.get("waivers", [])
        + intent.get("edge_rails", [])
        + intent.get("arrays", [])
        + intent.get("chains", [])
        + intent.get("matched_pairs", [])
        + intent.get("height_zones", [])
        + intent.get("bus_groups", [])
    )
    by_source: dict[str, int] = {}
    for c in claims:
        by_source[c["source"]["kind"]] = by_source.get(c["source"]["kind"], 0) + 1
    return {
        "valid": not errors, "errors": errors, "warnings": warnings,
        "intent_sha256": model.intent_hash(intent),
        "claims": {"total": len(claims), "hard": sum(model.is_hard(c) for c in claims),
                   "uncertain": sum(model.is_uncertain(c) for c in claims),
                   "confirmed_by_user": sum(bool(c.get("confirmed_by_user")) for c in claims),
                   "by_source": dict(sorted(by_source.items()))},
        "questions": infer.questions(intent),
    }
