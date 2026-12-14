# SPDX-License-Identifier: MIT
"""Deterministic role inference from the netlist (plan F2, task 2: "motifs").

Netlist facts and schematic evidence are used: reference prefix, footprint
library name, value, pin functions and types, nets, topology and symbol positions.
The PCB placement is never read, so the same intent comes out of
any placement of the same design (placing from scratch must not see the
expert's answer, P2).

Each claim carries a confidence.  Where the netlist cannot settle a fact (the
rail of a decap is shared by many ICs, a 4.7 uF cap on a rail that is both a
regulator output and an IC supply), the claim says so: the target keeps its
candidates and the confidence stays below ``UNCERTAIN_CONFIDENCE``.  Those
items become questions for the client model (with datasheets) or the user.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import NamedTuple

from ..ir import Board, Footprint, Pad, is_ground_net, is_power_net
from ..toolchain import sha256_file
from . import model
from .model import claim, natural_key

MOTIF = "motif"
SCHEMATIC_NEIGHBOR_RATIO = 1.7  # Runner-up must be this many times farther away.
SCHEMATIC_NEIGHBOR_RADIUS = 2 / 3  # Local radius relative to the two nearest candidates' separation.
SCHEMATIC_TARGET_CONFIDENCE = 0.8  # Soft placement evidence.


class _PairLeg(NamedTuple):
    chip: str
    function: str
    series_roles: tuple[str, ...]
    series_refs: tuple[str, ...]
    connector: str | None

# --------------------------------------------------------------------------- facts
POWER_FN = re.compile(r"^(VCC|VDD|VAA|AVDD|DVDD|PVDD|VDDA|VCCA|VCCB|V_\{CC[AB]?\}|VIN|VI|VBAT|VSYS|VBUS|VDDH|VDDIO|"
                      r"VPP|VS)\d*$")
GROUND_FN = re.compile(r"^(GND|VSS|AVSS|PVSS|DVSS|AGND|DGND|PGND|GNDA|GNDD|VSS_PA|EP|PAD)\w*$")
SW_FN = re.compile(r"^(SW|LX|VSW|SWITCH|PH|PHASE|LXA|LXB|SW_\d+|LX_\d+|DRVH|DRVL)\d*$")
CONTROL_FN = re.compile(r"^(FB|FB\+|FB-|COMP|VC|SS|SS/TR|VSET|VSET\d|RT|ILIM|TRK|NR|ADJ)\d*$")
REF_FN = re.compile(r"(REXT|RSET|IREF|ISET|RREF|RBIAS|RCAL|REF\+?|VREF|CREF\+?|IOUT\d*)$")
OUT_FN = re.compile(r"^(VO|VOUT|OUT|S|VOUT\d|SW_OUT)$")
IN_FN = re.compile(r"^(VI|VIN|IN|D|PVDD|VBUS)$")
ESD_VALUE = re.compile(
    r"(TVS|ESD|TPD\d|PESD|USBLC|SP0\d|RCLAMP|IP42|PRTR|SMAJ|SMBJ|SMCJ|SMDJ|P4KE|P6KE|1\.5KE|5KP|ZENER)",
    re.IGNORECASE,
)
LDO_VALUE = re.compile(r"(^78\d\d|^79\d\d|LM317|LM1117|AMS1117|LDO|AP21\d\d|MCP17\d\d|LP59\d\d|TLV7\d|XC62|RT9\d\d\d|"
                       r"NCP1117|LD1117|LD\d{4,5}|TPS7\w+|MIC5\d+|ADP1\d+)", re.IGNORECASE)
SOCKET_VALUE = re.compile(r"(SIMM|DIMM|SIM\d|SIM72|SODIMM)", re.IGNORECASE)
POLARIZED_LIB = re.compile(r"(^CP_|CP_Elec|CP_EIA|Tantal|Elec_|CP_Axial|CP_Radial)", re.IGNORECASE)

GROUND_NAMES = frozenset({"GND", "VSS", "AVSS", "PVSS", "PVSS1", "PVSS2", "DVSS", "AGND", "DGND", "PGND", "GNDA",
                          "VSS_PA"})
# a supply connector's nets are rails
POWER_CONNECTOR = re.compile(r"(POWER|PWR|SUPPLY|^VIN$|^DC|BATT?)", re.IGNORECASE)

CONNECTOR_PREFIXES = ("J", "P", "CN", "CON", "BUS", "USB", "X")
# anchored: "DSUB-9_..._MountingHolesOffset" is a connector, not a hole
MECH_LIB = re.compile(r"^(MountingHole|Plain_Hole|Hole_|Logo|Fiducial|Creative_Commons|.*_Logo)", re.IGNORECASE)


def fn(pad: Pad) -> str:
    """Pin function, upper case, without the ``_<pad number>`` suffix some libraries append."""
    f = (pad.function or "").strip().upper()
    num = str(pad.number).upper()
    if num and f.endswith("_" + num):
        f = f[: -len(num) - 1]
    return f


def pin_type(pad: Pad) -> str:
    return (pad.pin_type or "").split("+")[0]


def parse_farads(value: str) -> float | None:
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*([pnuµμm]?)\s*F?", value.replace("µ", "u"))
    if not m:
        return None
    num = float(m.group(1).replace(",", "."))
    unit = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1e-6 if num < 1000 else 1e-12}
    if m.group(2) == "" and not re.search(r"[pnuµμm]", value, re.IGNORECASE):
        return num * 1e-6 if num < 1 else None  # "0.1" is microfarads by convention; a bare integer is unknown
    return num * unit.get(m.group(2), 1.0)


@dataclass
class Facts:
    board: Board
    fp: dict[str, Footprint] = field(default_factory=dict)
    kind: dict[str, str] = field(default_factory=dict)
    on_net: dict[str, list[tuple[str, Pad]]] = field(default_factory=lambda: defaultdict(list))
    rails: set[str] = field(default_factory=set)
    grounds: set[str] = field(default_factory=set)
    sheets: int = 1

    def parts_on(self, net: str, kinds: tuple[str, ...] | None = None, exclude: str | None = None) -> list[str]:
        seen = []
        for ref, _pad in self.on_net.get(net, ()):
            if ref != exclude and ref not in seen and (kinds is None or self.kind[ref] in kinds):
                seen.append(ref)
        return seen

    def is_rail(self, net: str | None) -> bool:
        return bool(net) and (net in self.rails or net in self.grounds)

    def signal_nets(self, ref: str) -> list[str]:
        return [n for n in dict.fromkeys(p.net for p in self.fp[ref].pads if p.net) if not self.is_rail(n)]


def _family(fp: Footprint) -> str:
    lib = fp.lib_id.split(":")[-1]
    p, v = fp.prefix, fp.value
    if not fp.pads or MECH_LIB.search(lib) or p in ("H", "MH", "LOGO", "FID", "HOLE"):
        return "mechanical"
    max_drill = max(
        (
            float(max(pad.drill)) if isinstance(pad.drill, (tuple, list)) else float(pad.drill)
            for pad in fp.pads
            if pad.drill
        ),
        default=0.0,
    )
    desc_mech = f"{lib} {v}".lower()
    if (
        len(fp.pads) <= 2
        and all((not pad.net) or is_ground_net(pad.net) for pad in fp.pads)
        and (
            max_drill >= 2.0
            or any(tok in desc_mech for tok in ("mountinghole", "mounting_hole", "mount_hole", "mp_pad", "standoff"))
        )
    ):
        return "mechanical"
    if "TestPoint" in lib or p == "TP":
        return "test_point"
    if "Jumper" in lib or p in ("JP", "W", "SJ"):
        return "jumper"
    if p in ("BT", "BAT") and len({pad.net for pad in fp.pads if pad.net}) == 2 and re.search(
        r"BATTERY|COIN.?CELL|\b(?:CR|BR|LR|SR)\d{2,4}\b", f"{v} {lib}", re.IGNORECASE
    ):
        return "battery"
    # Check active oscillators BEFORE passive crystals: 4-pin TCXOs named Y1/X1 have a supply pin or Oscillator lib.
    if (
        "Oscillator" in lib
        or p in ("OSC", "G")
        or re.search(r"(TCXO|VCXO|OCXO|\bNT\d{4}\b)", f"{v} {lib}", re.IGNORECASE)
        or (
            p in ("Y", "X", "XTAL")
            and len(fp.pads) >= 3
            and any(
                (pad.net and is_power_net(pad.net) and not is_ground_net(pad.net))
                or fn(pad) in ("VDD", "VCC", "V+", "OE", "EN", "STBY", "OUT", "CLK")
                for pad in fp.pads
            )
        )
    ):
        return "oscillator"
    if (
        "Crystal" in lib
        or p in ("Y", "XTAL")
        or (
            p == "X"
            and 2 <= len(fp.pads) <= 4
            and re.search(
                r"(XTAL|XIN|XOUT|OSC_IN|OSC_OUT|KHZ|MHZ|32\.768|FC-?135|ABS05)",
                f"{v} {lib} " + " ".join(pad.net or "" for pad in fp.pads),
                re.IGNORECASE,
            )
        )
    ):
        return "crystal"
    if p in ("FL", "BAL") or re.search(r"(^SAW|SAFF|SAWF|^FIL_|BALUN|DIPLEX)", f"{v} {lib}", re.IGNORECASE):
        return "rf_filter"
    if p in ("M", "LS", "BZ", "SPK") or re.search(r"(MOTOR|HAPTIC|VYBRONICS|BUZZER|SPEAKER)", f"{v} {lib}", re.IGNORECASE):
        return "actuator"
    if p in ("C", "CP", "CV"):
        return "cap"
    if p in ("RV", "POT", "VR"):
        return "pot"
    if p in ("R", "RN", "RR"):
        return "res"
    if p in ("L", "FB"):
        return "ind"
    if p in ("D", "LED", "TVS", "Z", "ZD"):
        return "led" if ("LED" in lib.upper() or "LED" in v.upper() or p == "LED") else "diode"
    if p in ("Q", "T"):
        return "transistor"
    if p in ("SW", "S", "BTN", "K"):
        return "switch"
    if "Valve" in lib or "Tube" in lib:
        return "transistor"
    if p in ("U", "IC"):
        return "connector" if SOCKET_VALUE.search(v) or SOCKET_VALUE.search(lib) else "ic"
    if p in CONNECTOR_PREFIXES or "Conn" in lib or "Connector" in lib:
        return "connector"
    return "unknown"


def facts(board: Board) -> Facts:
    f = Facts(board)
    for fp in board.footprints:
        f.fp[fp.ref] = fp
        f.kind[fp.ref] = _family(fp)
        for pad in fp.pads:
            if pad.net:
                f.on_net[pad.net].append((fp.ref, pad))
    f.sheets = len({fp.sheet for fp in board.footprints if fp.sheet})
    for net, pads in f.on_net.items():
        if is_ground_net(net) or any(f.kind[r] == "ic" and fn(p) in GROUND_NAMES for r, p in pads):
            f.grounds.add(net)
        elif is_power_net(net) or any(f.kind[r] in ("ic", "connector") and (
                pin_type(p) in ("power_in", "power_out") or POWER_FN.match(fn(p))) for r, p in pads) or any(
                f.kind[r] == "connector" and POWER_CONNECTOR.search(f.fp[r].value) for r, _p in pads):
            f.rails.add(net)
    return f


# --------------------------------------------------------------------------- regulators
@dataclass
class Regulator:
    ref: str
    role: str
    inputs: set[str] = field(default_factory=set)
    outputs: set[str] = field(default_factory=set)
    sw: set[str] = field(default_factory=set)
    control: set[str] = field(default_factory=set)


def regulators(f: Facts) -> dict[str, Regulator]:
    out: dict[str, Regulator] = {}
    for ref, kind in f.kind.items():
        if kind != "ic":
            continue
        fp = f.fp[ref]
        names = {fn(p): p for p in fp.pads}
        sw = {p.net for p in fp.pads if p.net and SW_FN.match(fn(p))
              and any(f.kind[r] == "ind" for r in f.parts_on(p.net, exclude=ref))}
        if sw:
            reg = Regulator(ref, "converter_ic", sw=sw)
        elif ("ON" in names or "EN" in names) and ({"D", "S"} <= set(names) or "CAP" in names):
            reg = Regulator(ref, "power_switch")
        elif LDO_VALUE.search(fp.value) or ({"VI", "VO"} <= set(names)) or (
                {"VIN", "VOUT"} <= set(names) and len(fp.pads) <= 6):
            reg = Regulator(ref, "linear_regulator")
        else:
            continue
        for p in fp.pads:
            if not p.net or p.net in f.grounds:
                continue
            name, typ = fn(p), pin_type(p)
            if CONTROL_FN.match(name):
                if p.net not in f.rails:  # a feedback pin strapped to a supply rail selects a mode; the rail is no control net
                    reg.control.add(p.net)
            elif typ == "power_out" or OUT_FN.match(name):
                if p.net in f.rails or reg.role != "converter_ic":
                    reg.outputs.add(p.net)
            elif IN_FN.match(name) or (typ == "power_in" and reg.role != "converter_ic"):
                reg.inputs.add(p.net)  # a PMIC's VDDIO or VBAT is not the converter's input
        for net in sw:  # buck: SW -> L -> out;  boost: in -> L -> SW -> D -> out
            for r in f.parts_on(net, ("ind", "diode"), exclude=ref):
                for p in f.fp[r].pads:
                    if p.net and p.net != net and p.net not in f.grounds:
                        (reg.inputs if p.net in reg.inputs else reg.outputs).add(p.net)
        out[ref] = reg
    # Discrete-MOSFET switching converter motif (e.g. half-bridge / synchronous buck MPPT):
    # an inductor shares a non-rail switch node with >=2 transistors (or transistor + diode),
    # and a gate-driver IC drives one of those transistor gates (or the high-side transistor anchors it).
    known_sw = {n for r in out.values() for n in r.sw}
    for ind_ref, kind in f.kind.items():
        if kind != "ind":
            continue
        ind_fp = f.fp[ind_ref]
        if ind_fp.prefix == "FB":
            continue
        ind_nets = [p.net for p in ind_fp.pads if p.net and p.net not in f.grounds]
        if len(set(ind_nets)) != 2:
            continue
        for sw_net in ind_nets:
            if sw_net in known_sw or f.is_rail(sw_net):
                continue
            fets = f.parts_on(sw_net, ("transistor",))
            diodes = f.parts_on(sw_net, ("diode",))
            if len(fets) < 2 and not (fets and diodes):
                continue
            other_ind_net = next((n for n in ind_nets if n != sw_net), None)
            # Find gate-driver IC directly on SW_NODE or driving any FET gate (directly or via gate resistor).
            drivers: Counter[str] = Counter()
            in_rails: set[str] = set()
            for ic in f.parts_on(sw_net, ("ic",)):
                if ic not in out:
                    drivers[ic] += 2
            for q in fets:
                for qp in f.fp[q].pads:
                    if not qp.net or qp.net == sw_net or qp.net in f.grounds:
                        continue
                    if qp.net in f.rails or is_power_net(qp.net):
                        in_rails.add(qp.net)
                    for ic in f.parts_on(qp.net, ("ic",)):
                        if ic not in out:
                            drivers[ic] += 2
                    for res in f.parts_on(qp.net, ("res",)):
                        for rp in f.fp[res].pads:
                            if rp.net and rp.net != qp.net and not f.is_rail(rp.net):
                                for ic in f.parts_on(rp.net, ("ic",)):
                                    if ic not in out:
                                        drivers[ic] += 1
            if drivers:
                anchor_ic = min(drivers, key=lambda r: (-drivers[r], natural_key(r)))
                reg = out.setdefault(anchor_ic, Regulator(anchor_ic, "converter_ic"))
                reg.sw.add(sw_net)
                reg.inputs |= in_rails
                if other_ind_net:
                    reg.outputs.add(other_ind_net)
                known_sw.add(sw_net)
                break
        else:
            # Integrated switching buck without pin-function labels (e.g. KiCad 5):
            # inductor + diode + 1 small IC sharing a non-rail switch node, with output on a power rail.
            for sw_net in ind_nets:
                if sw_net in known_sw or f.is_rail(sw_net):
                    continue
                other_ind_net = next((n for n in ind_nets if n != sw_net), None)
                if not other_ind_net or (other_ind_net not in f.rails and not is_power_net(other_ind_net)):
                    continue
                diodes = f.parts_on(sw_net, ("diode",))
                ics = [r for r in f.parts_on(sw_net, ("ic",)) if r not in out and len(f.fp[r].pads) <= 16]
                if diodes and len(ics) == 1:
                    ic = ics[0]
                    reg = out.setdefault(ic, Regulator(ic, "converter_ic"))
                    reg.sw.add(sw_net)
                    reg.outputs.add(other_ind_net)
                    for p in f.fp[ic].pads:
                        if (
                            p.net
                            and p.net != sw_net
                            and p.net != other_ind_net
                            and p.net not in f.grounds
                            and (p.net in f.rails or is_power_net(p.net))
                        ):
                            reg.inputs.add(p.net)
                    known_sw.add(sw_net)
                    break
    return out


# --------------------------------------------------------------------------- inference
class Inference:
    def __init__(self, board: Board):
        self.f = facts(board)
        self.regs = regulators(self.f)
        self.parts: dict[str, dict] = {}
        self.questions: list[dict] = []
        self.sw_nets = {n for r in self.regs.values() for n in r.sw}
        self.control_nets = {n for r in self.regs.values() for n in r.control}
        for reg in self.regs.values():  # a converter's input and output are rails whatever their names (pic: VPP)
            self.f.rails |= {n for n in reg.inputs | reg.outputs if n not in self.f.grounds}
        # every part that drives a rail from a power output pin (regulators, and ICs with an internal LDO)
        self.sources: dict[str, list[str]] = defaultdict(list)
        for ref, kind in self.f.kind.items():
            if kind != "ic":
                continue
            outs = set(self.regs[ref].outputs) if ref in self.regs else set()
            outs |= {p.net for p in self.f.fp[ref].pads if p.net and pin_type(p) == "power_out"}
            for net in sorted(outs, key=natural_key):
                self.sources[net].append(ref)

    # ---- helpers
    def set(self, ref: str, role: str, conf: float, why: str, target: dict | None = None,
            tconf: float | None = None, twhy: str | None = None) -> None:
        part = {"role": claim(role, MOTIF, conf, ref=why)}
        if target is not None:
            part["target"] = claim(target, MOTIF, conf if tconf is None else tconf, ref=twhy or why)
        self.parts[ref] = part

    def reg_of_net(self, net: str, which: str) -> list[str]:
        return sorted((r.ref for r in self.regs.values() if net in getattr(r, which)), key=natural_key)

    def crystal_nets(self) -> dict[str, str]:
        out = {}
        for ref, kind in self.f.kind.items():
            if kind == "crystal":
                for p in self.f.fp[ref].pads:
                    if p.net and not self.f.is_rail(p.net):
                        out[p.net] = ref
        return out

    def power_pins(self, ref: str, net: str) -> list[str]:
        return sorted({str(p.number) for p in self.f.fp[ref].pads if p.net == net}, key=natural_key)

    def supply_pins(self, ref: str, net: str) -> int:
        """Pins of ``ref`` that draw supply from ``net`` (power-input type or a supply pin name)."""
        fp = self.f.fp[ref]
        explicit = sum(
            1
            for p in fp.pads
            if p.net == net
            and pin_type(p) != "power_out"
            and (pin_type(p) in ("power", "power_in") or POWER_FN.match(fn(p)))
        )
        if explicit > 0:
            return explicit
        # Fallback for PCBs without schematic pin metadata (e.g. post-route copies, Altium imports):
        # if ``net`` is a known power rail and this IC also touches a ground net (and has no explicit
        # pin metadata contradicting power_in, nor sources ``net``), count its rail-connected pads.
        if net in self.f.rails and ref not in self.sources.get(net, ()):
            has_gnd = any(p.net in self.f.grounds for p in fp.pads)
            if has_gnd:
                unannotated = sum(
                    1
                    for p in fp.pads
                    if p.net == net and not p.pin_type and not p.function
                )
                if unannotated > 0:
                    return unannotated
        return 0

    def loads(self, net: str) -> list[str]:
        """ICs that draw supply from ``net`` (ESD arrays only clamp it)."""
        return [r for r in self.f.parts_on(net, ("ic",)) if self.supply_pins(r, net)
                and not ESD_VALUE.search(self.f.fp[r].value)]

    @staticmethod
    def _norm_sheet(sheet: str | None) -> str | None:
        if not sheet:
            return None
        s = sheet.strip("/")
        return s or "/"

    @classmethod
    def _fp_sheets(cls, fp: Footprint) -> set[str]:
        sheets: set[str] = set()
        if ns := cls._norm_sheet(fp.sheet):
            sheets.add(ns)
        if fp.unit_sheets:
            for k in fp.unit_sheets:
                if nk := cls._norm_sheet(k):
                    sheets.add(nk)
        return sheets

    @classmethod
    def _pos_on_sheet(cls, fp: Footprint, sheet: str | None) -> tuple[float, float] | None:
        ns = cls._norm_sheet(sheet)
        if ns and fp.unit_sheets:
            for k, pos in fp.unit_sheets.items():
                if cls._norm_sheet(k) == ns:
                    return pos
        if ns and cls._norm_sheet(fp.sheet) == ns:
            return fp.schematic_position
        return None

    def local(self, refs: list[str], near: str) -> list[str]:
        """On a multi-sheet design, the refs sharing any schematic sheet with ``near``."""
        if self.f.sheets <= 1:
            return list(refs)
        near_sheets = self._fp_sheets(self.f.fp[near])
        if not near_sheets:
            return []
        return [r for r in refs if self._fp_sheets(self.f.fp[r]) & near_sheets]

    def _schematic_decap_target(self, ref: str, rail: str, candidates: list[str]) -> dict | None:
        cap = self.f.fp[ref]
        cap_sheet = self._norm_sheet(cap.sheet)
        if not cap_sheet:
            return None
        local = [self.f.fp[r] for r in set(candidates) if cap_sheet in self._fp_sheets(self.f.fp[r])]
        if len(local) == 1 and self.f.kind[local[0].ref] == "ic":
            winner = local[0].ref
            return claim(
                {"ref": winner, "net": rail, "pins": self.power_pins(winner, rail)},
                "schematic", SCHEMATIC_TARGET_CONFIDENCE, ref=cap.sheet,
                detail=f"{ref} is the only candidate IC load on sheet {cap.sheet} for {rail}",
            )
        cap_pos = self._pos_on_sheet(cap, cap_sheet)
        if cap_pos is None or len(local) < 2:
            return None
        local_pos = [(fp, self._pos_on_sheet(fp, cap_sheet)) for fp in local]
        if any(pos is None for _, pos in local_pos):
            return None
        ranked = sorted((math.dist(cap_pos, pos), fp.ref, pos) for fp, pos in local_pos if pos is not None)
        (nearest, winner, win_pos), (second, runner_up, run_pos) = ranked[:2]
        spacing = math.dist(win_pos, run_pos)
        if not spacing or second < SCHEMATIC_NEIGHBOR_RATIO * nearest or nearest > SCHEMATIC_NEIGHBOR_RADIUS * spacing:
            return None
        return claim(
            {"ref": winner, "net": rail, "pins": self.power_pins(winner, rail)},
            "schematic", SCHEMATIC_TARGET_CONFIDENCE, ref=cap.sheet,
            detail=f"{ref} is {nearest:.1f} sheet units from {winner} and {second:.1f} from {runner_up} on {rail}",
        )

    # ---- passes
    def run(self) -> None:
        crystal_nets = self.crystal_nets()
        for ref in sorted(self.f.fp, key=natural_key):
            kind = self.f.kind[ref]
            getattr(self, f"_{kind}", self._other)(ref, crystal_nets)
        self._apply_schematic_branches()
        for ref, part in self.parts.items():
            target = part.get("target", {}).get("value", {})
            rail = target.get("net")
            if part["role"]["value"] != "decap" or not rail or target.get("ref"):
                continue
            ic_cands = list(target.get("candidates", []))
            candidates = ic_cands if ic_cands else self.f.parts_on(rail, ("connector",))
            if schematic := self._schematic_decap_target(ref, rail, candidates):
                part["target"] = schematic

    def _apply_schematic_branches(self) -> None:
        roles = {ref: part["role"]["value"] for ref, part in self.parts.items()}
        pad_nets = defaultdict(set)
        for net, pads in self.f.on_net.items():
            for ref, pad in pads:
                pad_nets[ref, str(pad.number)].add(net)
        for sheet, groups in self.f.board.schematic_branches.items():
            for group in groups:
                group_nets = set().union(*(pad_nets[ref, pin] for ref, pin in group))
                if len(group_nets) != 1 or any(len(pad_nets[ref, pin]) != 1 for ref, pin in group):
                    continue
                rail = next(iter(group_nets))
                if rail not in self.f.rails:
                    continue
                members = sorted({ref for ref, _ in group}, key=natural_key)
                load_refs = set(self.loads(rail))
                loads = [ref for ref in members if ref in load_refs or roles[ref] == "connector"]
                bank = [ref for ref in members if roles[ref] == "bulk_cap"]
                driver = any(roles[ref] == "converter_inductor" or ref in self.sources[rail] for ref in members)
                for ref in members:
                    part = self.parts[ref]
                    target = part.get("target", {}).get("value", {})
                    if roles[ref] not in ("decap", "bulk_cap") or target.get("net") != rail or target.get("ref"):
                        continue
                    if roles[ref] == "decap" and len(loads) == 1:
                        dest = loads[0]
                        pins = sorted({pin for owner, pin in group if owner == dest}, key=natural_key)
                        value = {"ref": dest, "net": rail, "pins": pins}
                    elif not loads and len(bank) >= 2 and (driver or len(bank) >= 3):
                        part["role"] = claim("bulk_cap", "schematic", 0.8, ref=sheet,
                                             detail="Capacitor in a shared supply bank")
                        value = {"scope": "rail", "net": rail}
                    else:
                        continue
                    part["target"] = claim(value, "schematic", 0.8, ref=sheet,
                                           detail="Continuous local wire: " + ", ".join(members))

    def _battery(self, ref: str, _c) -> None:
        self.set(ref, "battery", 0.85, "battery reference and cell or battery symbol on two nets")

    def _other(self, ref: str, _c) -> None:
        self.set(ref, "unknown", 0.0, "no rule matched")

    def _mechanical(self, ref: str, _c) -> None:
        self.set(ref, "mechanical", 0.95, "hole, logo or padless footprint")

    def _test_point(self, ref: str, _c) -> None:
        self.set(ref, "test_point", 0.95, "test point footprint")

    def _jumper(self, ref: str, _c) -> None:
        self.set(ref, "jumper", 0.9, "jumper footprint or prefix")

    def _switch(self, ref: str, _c) -> None:
        self.set(ref, "switch", 0.9, "switch prefix")

    def _transistor(self, ref: str, _c) -> None:
        self.set(ref, "transistor", 0.9, "discrete active device (prefix Q/T or valve)")

    def _oscillator(self, ref: str, _c) -> None:
        self.set(ref, "oscillator", 0.85, "oscillator/TCXO footprint or prefix")

    def _rf_filter(self, ref: str, _c) -> None:
        self.set(ref, "signal_passive", 0.85, "RF/SAW filter or balun")

    def _actuator(self, ref: str, _c) -> None:
        self.set(ref, "signal_passive", 0.85, "electromechanical actuator (motor/haptic/buzzer)")

    def _connector(self, ref: str, _c) -> None:
        fp = self.f.fp[ref]
        lib = fp.lib_id.split(":")[-1]
        nets = {p.net for p in fp.pads if p.net}
        if "PinHeader_1x01" in lib and len(fp.pads) == 1:
            self.set(ref, "test_point", 0.7, "single-pin header (probe point)")
        else:
            self.set(ref, "connector", 0.9 if nets else 0.6, "connector prefix or footprint")

    def _ic(self, ref: str, _c) -> None:
        fp = self.f.fp[ref]
        if ref in self.regs:
            reg = self.regs[ref]
            self.set(ref, reg.role, 0.9 if reg.role == "converter_ic" else 0.8,
                     {"converter_ic": "switch-node pin to an inductor", "power_switch": "ON/EN with D/S or CAP pins",
                      "linear_regulator": "VI/VO pins or regulator part number"}[reg.role])
            return
        if ESD_VALUE.search(fp.value) or ESD_VALUE.search(fp.description):
            conns = Counter(r for p in fp.pads if p.net and p.net not in self.f.grounds
                            for r in self.f.parts_on(p.net, ("connector",)))
            target = self._best(conns)
            self.set(ref, "esd", 0.9, "ESD part number", target, 0.9 if target["ref"] else 0.4, "connector on its nets")
            return
        self.set(ref, "ic", 0.9, "active multi-pin part")

    @staticmethod
    def _best(counts: Counter) -> dict:
        if not counts:
            return {"ref": None, "candidates": []}
        top = max(counts.values())
        best = sorted((r for r, c in counts.items() if c == top), key=natural_key)
        return {"ref": best[0]} if len(best) == 1 else {"ref": None, "candidates": best}

    def _crystal(self, ref: str, _c) -> None:
        ics = Counter()
        for p in self.f.fp[ref].pads:
            if not p.net or p.net in self.f.grounds:
                continue
            for r in self.f.parts_on(p.net, ("ic", "transistor"), exclude=ref):
                ics[r] += 2
            for r in self.f.parts_on(p.net, ("res",), exclude=ref):  # Pierce oscillator through a resistor
                for q in self.f.fp[r].pads:
                    if q.net and q.net != p.net:
                        for s in self.f.parts_on(q.net, ("ic",)):
                            ics[s] += 1
        target = self._best(ics)
        self.set(ref, "crystal", 0.95, "crystal footprint", target, 0.9 if target["ref"] else 0.4,
                 "IC on the crystal nets")

    def _led(self, ref: str, _c) -> None:
        self.set(ref, "led", 0.95, "LED footprint or value")

    def _diode(self, ref: str, crystal_nets) -> None:
        fp = self.f.fp[ref]
        nets = [p.net for p in fp.pads if p.net]
        if any(n in self.sw_nets for n in nets):
            reg = next(r.ref for r in self.regs.values() if set(nets) & r.sw)
            self.set(ref, "converter_diode", 0.9, "diode on a converter switch node", {"ref": reg})
            return
        ground = any(n in self.f.grounds for n in nets)
        if ground and (ESD_VALUE.search(fp.value) or ESD_VALUE.search(fp.description) or re.fullmatch(r"\d+V\d*", fp.value)):
            conns = Counter()
            switches = Counter()
            fuses = Counter()
            for n in nets:
                if n in self.f.grounds:
                    continue
                for r in self.f.parts_on(n, ("connector",)):
                    conns[r] += 1
                for j in self.f.parts_on(n, ("jumper",)):  # through a jumper to its connector
                    for q in self.f.fp[j].pads:
                        if q.net and q.net != n:
                            for r in self.f.parts_on(q.net, ("connector",)):
                                conns[r] += 1
                for r in self.f.parts_on(n, ("transistor", "unknown", "ic")):
                    rfp = self.f.fp[r]
                    if rfp.prefix == "Q":
                        switches[r] += 2
                    elif rfp.prefix == "F":
                        fuses[r] += 1
            # Power-rail surge/clamp TVS diodes protecting a power switch (Q*) sit tightly
            # adjacent to the switch drain/bus (or fuse/power entry when no switch shares the net).
            is_power_tvs = bool(re.search(r"(SM[BCDE]J|P[46]KE|1\.5KE|5KP|D_SM[BC])", f"{fp.value} {fp.lib_id}", re.IGNORECASE))
            if is_power_tvs and switches:
                target = self._best(switches)
                why = "power switch on clamped rail"
            elif conns:
                target = self._best(conns)
                why = "connector on its signal net"
            elif switches:
                target = self._best(switches)
                why = "power switch on protected rail"
            elif fuses:
                target = self._best(fuses)
                why = "fuse on protected rail"
            else:
                target = self._best(conns)
                why = "connector on its signal net"
            self.set(ref, "esd", 0.9, "TVS/ESD diode to ground", target, 0.9 if target["ref"] else 0.4, why)
            return
        self.set(ref, "diode", 0.8, "discrete diode")

    def _pot(self, ref: str, crystal_nets) -> None:
        if self._converter_control(ref):
            return
        self.set(ref, "signal_passive", 0.6, "potentiometer")

    def _converter_control(self, ref: str) -> bool:
        """The part sits on a converter control net, directly or through one resistor or pot."""
        nets = {p.net for p in self.f.fp[ref].pads if p.net}
        hit = nets & self.control_nets
        if not hit:
            for n in nets - self.f.grounds - self.f.rails:
                for r in self.f.parts_on(n, ("res", "pot", "cap"), exclude=ref):
                    hit |= {p.net for p in self.f.fp[r].pads if p.net} & self.control_nets
        if not hit:
            return False
        reg = next(r.ref for r in self.regs.values() if hit & r.control)
        self.set(ref, "converter_control", 0.85, "on a converter feedback/compensation net", {"ref": reg})
        return True

    def _ind(self, ref: str, _c) -> None:
        nets = [p.net for p in self.f.fp[ref].pads if p.net]
        if any(n in self.sw_nets for n in nets):
            reg = next(r.ref for r in self.regs.values() if set(nets) & r.sw)
            self.set(ref, "converter_inductor", 0.95, "inductor on a converter switch node", {"ref": reg})
        elif len(set(nets)) == 2 and all(n in self.f.rails for n in nets):
            self.set(ref, "rail_filter", 0.85, "inductor between two rails")
        else:
            self.set(ref, "signal_passive", 0.6, "inductor in a signal path")

    # ---- resistors
    def _res(self, ref: str, crystal_nets) -> None:
        fp = self.f.fp[ref]
        nets = [p.net for p in fp.pads if p.net]
        if self._converter_control(ref):
            return
        xtal = [crystal_nets[n] for n in nets if n in crystal_nets]
        if xtal:
            self.set(ref, "crystal_aux", 0.85, "resistor on a crystal net", {"ref": xtal[0]})
            return
        leds = [r for n in nets if not self.f.is_rail(n) for r in self.f.parts_on(n, ("led",))]
        if leds:
            self.set(ref, "led_resistor", 0.9, "resistor in series with an LED", {"ref": leds[0]})
            return
        if len(fp.pads) > 3:  # resistor array: common pin on a rail
            rail = Counter(n for n in nets if n in self.f.rails).most_common(1)
            gnd = Counter(n for n in nets if n in self.f.grounds).most_common(1)
            role = "pull_up" if rail else "pull_down" if gnd else "series_resistor"
            self.set(ref, role, 0.75, "resistor array with a common pin")
            return
        signal = [n for n in nets if not self.f.is_rail(n)]
        rails = [n for n in nets if n in self.f.rails]
        grounds = [n for n in nets if n in self.f.grounds]
        ref_pins = [(r, fn(p)) for n in signal for r, p in self.f.on_net[n]
                    if self.f.kind[r] == "ic" and REF_FN.search(fn(p))]
        if ref_pins and (rails or grounds or len(signal) == 1):
            self.set(ref, "bias_resistor", 0.8, f"on reference pin {ref_pins[0][1]}", {"ref": ref_pins[0][0]})
            return
        divider = self._divider(ref, signal)
        if divider:
            self.set(ref, "divider_resistor", 0.7, f"divider tap {divider}")
            return
        transistor_pins = [(r, fn(p)) for n in signal for r, p in self.f.on_net[n] if self.f.kind[r] == "transistor"]
        if len(signal) == 1 and (rails or grounds):
            base = any(name.startswith(("B", "G")) for _r, name in transistor_pins)
            if transistor_pins and not base:
                self.set(ref, "signal_passive", 0.6, "emitter/collector/cathode resistor")
            elif grounds and self._termination(ref, signal[0]):
                self.set(ref, "termination", 0.75, "low-value resistor from a connector net to ground")
            else:
                self.set(ref, "pull_up" if rails else "pull_down", 0.75, "resistor from a signal net to a rail")
            return
        if len(signal) == 2:
            ics = [{r for r, _p in self.f.on_net[n] if self.f.kind[r] == "ic"} for n in signal]
            if transistor_pins and not any(ics):
                base = any(name.startswith(("B", "G")) for _r, name in transistor_pins)
                to_conn = any(self.f.parts_on(n, ("connector",)) for n in signal)  # back-termination to a jack
                self.set(ref, "series_resistor" if base or to_conn else "signal_passive", 0.6,
                         "resistor at a transistor" + (" toward a connector" if to_conn else ""))
            elif ics[0] and ics[0] == ics[1] and len(ics[0]) == 1:
                self.set(ref, "bias_resistor", 0.6, "resistor between two pins of one IC", {"ref": next(iter(ics[0]))})
            else:
                self.set(ref, "series_resistor", 0.75, "resistor between two signal nets")
            return
        if len(set(rails)) == 2 or (rails and grounds):
            if rails and grounds:
                self.set(ref, "signal_passive", 0.8, "resistor shunting a power rail to ground")
            else:
                self.set(ref, "rail_filter", 0.7, "resistor between two rails")
            return
        self.set(ref, "unknown", 0.0, "no resistor rule matched")

    def _termination(self, ref: str, net: str) -> bool:
        ohms = _parse_ohms(self.f.fp[ref].value)
        return ohms is not None and ohms <= 150 and bool(self.f.parts_on(net, ("connector",)))

    def _divider(self, ref: str, signal: list[str]) -> str | None:
        for n in signal:
            res = self.f.parts_on(n, ("res",))
            others = [r for r in self.f.parts_on(n) if self.f.kind[r] not in ("res",)]
            if len(res) != 2 or any(self.f.kind[r] == "transistor" for r in others):
                continue
            if any(self._termination(r, n) and any(p.net in self.f.grounds for p in self.f.fp[r].pads) for r in res):
                continue  # a 75-ohm load at a jack with its series resistor is a termination, not a divider
            ends = []
            for r in res:
                ends += [p.net for p in self.f.fp[r].pads if p.net and p.net != n]
            if any(e in self.f.grounds for e in ends) and len(set(ends)) == 2 and others:
                return n
        return None

    # ---- capacitors
    def _cap(self, ref: str, crystal_nets) -> None:
        fp = self.f.fp[ref]
        nets = [p.net for p in fp.pads if p.net]
        if len(set(nets)) < 2:
            self.set(ref, "unknown", 0.0, "capacitor with fewer than two nets")
            return
        if self._converter_control(ref):
            return
        xtal = [crystal_nets[n] for n in nets if n in crystal_nets]
        grounds = [n for n in nets if n in self.f.grounds]
        signal = [n for n in nets if not self.f.is_rail(n)]
        farads = parse_farads(fp.value)
        if xtal and grounds and (farads is None or farads <= 220e-12):
            self.set(ref, "crystal_load_cap", 0.95, "capacitor from a crystal net to ground", {"ref": xtal[0]})
            return
        if len(signal) == 2:
            self.set(ref, "coupling_cap", 0.75, "capacitor in series between two signal nets")
            return
        if len(signal) == 1:
            net = signal[0]
            dec = [(r, p) for r, p in self.f.on_net[net] if self.f.kind[r] == "ic" and fn(p).startswith("DEC")]
            if dec:
                r = dec[0][0]
                self.set(ref, "decap", 0.9, f"on decoupling pin {fn(dec[0][1])}",
                         {"ref": r, "net": net, "pins": self.power_pins(r, net)})
                return
            active = [r for r in self.f.parts_on(net, exclude=ref) if self.f.kind[r] not in ("cap", "res", "pot")]
            ics = [r for r in active if self.f.kind[r] == "ic"]
            if len(active) == 1 and ics:
                pin = next(fn(p) for p in self.f.fp[ics[0]].pads if p.net == net)
                self.set(ref, "pin_cap", 0.8, f"capacitor on pin {pin}", {"ref": ics[0], "pins": self.power_pins(ics[0], net)})
            else:
                self.set(ref, "signal_passive", 0.6, "capacitor on a signal node")
            return
        rail = next((n for n in nets if n in self.f.rails), None)
        if rail is None or not grounds:
            self.set(ref, "signal_passive", 0.5, "capacitor between two rails")
            return
        self._rail_cap(ref, rail)

    def _rail_cap(self, ref: str, rail: str) -> None:
        fp = self.f.fp[ref]
        farads = parse_farads(fp.value)
        polar = bool(POLARIZED_LIB.search(fp.lib_id.split(":")[-1]))
        srcs, ins = self.sources.get(rail, []), self.reg_of_net(rail, "inputs")
        loads = self.loads(rail)
        if self._small(ref):
            self._decap(ref, rail, loads, srcs, ins)
            return
        if not loads and not srcs and not ins:
            self.set(ref, "bulk_cap", 0.8, "large capacitor on a rail with no IC load", {"net": rail})
            return
        big = [r for r in self.f.parts_on(rail, ("cap",))
               if not self._small(r) and any(p.net in self.f.grounds for p in self.f.fp[r].pads)]
        if len(big) > 3 or polar and not (srcs or ins):
            self.set(ref, "bulk_cap", 0.8, "one of many large capacitors on the rail" if len(big) > 3
                     else "polarized capacitor on a rail", {"net": rail})
            return
        other_loads = [r for r in loads if r not in srcs and r not in self.regs]
        if self.f.sheets > 1 and not polar and (farads is None or farads < 10e-6):
            near_loads, near_regs = self.local(other_loads, ref), self.local(srcs + ins, ref)
            if near_loads and not near_regs:  # drawn next to its load, away from the regulator
                self._decap(ref, rail, near_loads, [], [], conf=0.6)
                return
        if srcs or ins:
            shared = [r for r in srcs if r in ins]
            if shared or not srcs:
                role, regs = "regulator_input_cap", shared or ins
            else:
                role, regs = "regulator_output_cap", srcs
            near_regs = self.local(regs, ref) if self.f.sheets > 1 else []
            conf = 0.75 if (polar or not other_loads or near_regs) else 0.5
            if shared:  # one regulator's input and output pins share the rail: which pin it serves is not known
                conf = 0.5
            target = {"ref": regs[0], "net": rail} if len(regs) == 1 else {"ref": None, "net": rail, "candidates": regs}
            self.set(ref, role, conf, "large capacitor on a regulator rail", target, conf if len(regs) == 1 else 0.4)
            return
        if farads is not None and farads >= 10e-6:
            self.set(ref, "bulk_cap", 0.65, "10 uF or more on a rail", {"net": rail})
            return
        self._decap(ref, rail, loads, srcs, ins, conf=0.7)

    def _small(self, ref: str) -> bool:
        fp = self.f.fp[ref]
        farads = parse_farads(fp.value)
        return farads is not None and farads <= 1.0e-6 and not POLARIZED_LIB.search(fp.lib_id.split(":")[-1])

    def _decap(self, ref: str, rail: str, loads: list[str], srcs: list[str], ins: list[str], conf: float = 0.9) -> None:
        group = self._connector_group(ref, rail)
        if group:
            self.set(ref, "decap", conf, "one of a set of identical capacitors, one per identical connector",
                     {"ref": None, "net": rail, "candidates": group}, 0.4, "which connector is a placement choice")
            return
        near, near_srcs = self.local(loads, ref), self.local(srcs, ref)
        if self.f.sheets > 1 and not near and near_srcs:  # drawn next to the regulator that drives the rail
            self.set(ref, "regulator_output_cap", 0.7, "capacitor on the regulator's sheet",
                     {"ref": near_srcs[0], "net": rail})
            return
        cands = near or loads
        if not cands:
            if ins or srcs:
                role = "regulator_input_cap" if ins else "regulator_output_cap"
                self.set(ref, role, 0.7, "small capacitor on a rail that only a regulator touches",
                         {"ref": (ins or srcs)[0], "net": rail})
                return
            conns = self.f.parts_on(rail, ("connector",))
            target = {"ref": conns[0], "net": rail} if len(conns) == 1 else {"ref": None, "net": rail, "candidates": conns}
            self.set(ref, "decap", conf * 0.8, "small capacitor on a rail with no IC load", target,
                     0.7 if len(conns) == 1 else 0.3)
            return
        if all(r in self.regs for r in cands) and len(cands) == 1 and rail in self.regs[cands[0]].inputs:
            self.set(ref, "regulator_input_cap", 0.75, "small capacitor on the regulator's input",
                     {"ref": cands[0], "net": rail})
            return
        pins = sorted(((self.supply_pins(r, rail), r) for r in cands), key=lambda t: (-t[0], natural_key(t[1])))
        sheet = " of the sheet" if self.f.sheets > 1 and near else ""
        if len(cands) == 1:
            r = cands[0]
            self.set(ref, "decap", conf, "small capacitor on an IC supply rail",
                     {"ref": r, "net": rail, "pins": self.power_pins(r, rail)}, conf, "only IC on that rail" + sheet)
        elif pins[0][0] >= 4 and pins[0][0] >= 3 * pins[1][0] and self._decap_count(ref, rail) <= pins[0][0]:
            r = pins[0][1]
            self.set(ref, "decap", conf, "small capacitor on an IC supply rail",
                     {"ref": r, "net": rail, "pins": self.power_pins(r, rail)}, 0.65,
                     f"{r} has {pins[0][0]} of the supply pins on that rail{sheet}")
        else:
            self.set(ref, "decap", conf, "small capacitor on an IC supply rail",
                     {"ref": None, "net": rail, "candidates": sorted(cands, key=natural_key)}, 0.3,
                     "several ICs share the rail" + sheet + "; the netlist does not say which one")

    def _decap_count(self, ref: str, rail: str) -> int:
        """Small rail-to-ground capacitors on ``rail`` in ``ref``'s scope (its sheet on a multi-sheet design)."""
        rail_caps = [r for r in self.f.parts_on(rail, ("cap",)) if any(p.net in self.f.grounds for p in self.f.fp[r].pads)]
        big = [r for r in rail_caps if not self._small(r)]
        medium = [r for r in big if (parse_farads(self.f.fp[r].value) or 1.0) < 10e-6
                  and not POLARIZED_LIB.search(self.f.fp[r].lib_id.split(":")[-1])]
        caps = [r for r in rail_caps if self._small(r)] + (medium if len(big) <= 3 else [])  # medium ones are decaps too
        return len(self.local(caps, ref))

    def _connector_group(self, ref: str, rail: str) -> list[str] | None:
        fp = self.f.fp[ref]
        twins = [r for r in self.f.parts_on(rail, ("cap",)) if self.f.fp[r].value == fp.value
                 and self.f.fp[r].lib_id == fp.lib_id and any(p.net in self.f.grounds for p in self.f.fp[r].pads)]
        conns = self.f.parts_on(rail, ("connector",))
        by_lib = Counter(self.f.fp[c].lib_id for c in conns)
        for lib, n in by_lib.items():
            if n >= 2 and n == len(twins):
                return sorted((c for c in conns if self.f.fp[c].lib_id == lib), key=natural_key)
        return None

    # ---- nets, pairs, blocks
    _NC_RF = re.compile(r"(^RF\d*|50.?OHM|75.?OHM|ANTENNA|COAX)", re.IGNORECASE)
    _NC_DIFF = re.compile(r"(DIFF|USB|PCIE|SATA|HDMI|LVDS|MIPI|DSI|CSI|ETH|CAN|RS485)", re.IGNORECASE)
    _NC_HS = re.compile(r"(RMII|RGMII|SDIO|QSPI|SPI|DDR|SDRAM|HIGH.?SPEED|HS_)", re.IGNORECASE)
    _NC_PWR = re.compile(r"(POWER|PWR|HIGH.?CURR|12V|24V|48V|VBAT|VIN|5V|3V3|VBUS)", re.IGNORECASE)
    _CLK_NET = re.compile(r"(^|[/_\-])(MCLK|SCLK|BCLK|PCLK|HCLK|HSE_CLK|LSE_CLK|REF_?CLK|SYS_?CLK|OSC_?CLK|XTAL_?CLK|CLK_?(IN|OUT)|CLOCK)($|[/_\-\d])", re.IGNORECASE)

    def _netclass_map(self) -> tuple[dict[str, object], float]:
        by_name = {nc.name: nc for nc in self.f.board.netclasses}
        default_nc = by_name.get("Default") or by_name.get("kicad_default")
        def_w = float(default_nc.track_width) if default_nc and default_nc.track_width else 0.2
        net_to_nc = {}
        for n in self.f.board.nets:
            nc = by_name.get(n.netclass)
            if nc is not None and nc.name not in ("Default", "kicad_default"):
                net_to_nc[n.name] = nc
        return net_to_nc, def_w

    def nets(
        self,
        pair_claims: list[dict] | None = None,
        *,
        kelvin_nets: set[str] | None = None,
        power_trunk_nets: set[str] | None = None,
    ) -> dict:
        from ..eval.emc_safety import _PRECISION_AFE_NET_RE

        out = {}
        xtal = self.crystal_nets()
        net_to_nc, def_w = self._netclass_map()
        dp_nets: set[str] = set()
        for pc in (pair_claims or []):
            if not model.is_uncertain(pc):
                dp_nets.add(pc["value"]["positive"])
                dp_nets.add(pc["value"]["negative"])
        kelvin_set = kelvin_nets or set()
        trunk_set = power_trunk_nets or set()
        for net in sorted(self.f.on_net, key=natural_key):
            rail = "ground" if net in self.f.grounds else "power" if net in self.f.rails else "signal"
            nc = net_to_nc.get(net)
            nc_name = nc.name if nc is not None else ""
            if net in self.sw_nets:
                cls, conf, why = "SW_NODE", 0.95, "converter switch node"
            elif net in kelvin_set:
                cls, conf, why = "SENSITIVE_ANALOG", 0.85, "4-terminal shunt Kelvin sense pair"
            elif net in self.control_nets or net in xtal:
                cls, conf, why = "SENSITIVE_ANALOG", 0.85, "converter control or crystal net"
            elif rail == "signal" and len(self.f.on_net[net]) >= 2 and not net.lower().startswith("unconnected-") and _PRECISION_AFE_NET_RE.search(net):
                cls, conf, why = "SENSITIVE_ANALOG", 0.80, "precision analog/metrology net"
            elif nc is not None and self._NC_RF.search(nc_name):
                cls, conf, why = "RF", 0.9, f"board netclass {nc_name}"
            elif net in dp_nets or (nc is not None and self._NC_DIFF.search(nc_name) and rail == "signal"):
                cls, conf, why = "DIFF_PAIR", 0.85, (f"board netclass {nc_name}" if nc_name else "confirmed differential pair")
            elif nc is not None and self._NC_HS.search(nc_name) and rail == "signal":
                cls, conf, why = "HIGH_SPEED", 0.85, f"board netclass {nc_name}"
            elif rail == "signal" and self._CLK_NET.search(net):
                cls, conf, why = "CLOCK", 0.8, "clock net name"
            elif (
                net in trunk_set
                or any(net in (r.inputs | r.outputs) for r in self.regs.values() if r.role == "converter_ic")
                or (rail == "power" and nc is not None and (self._NC_PWR.search(nc_name) or nc.track_width >= 2.0 * def_w))
            ):
                cls, conf, why = "POWER_HIGH_CURRENT", (0.85 if (nc is not None or net in trunk_set) else 0.6), (
                    f"board netclass {nc_name}" if nc is not None
                    else ("power switch/shunt high-current trunk" if net in trunk_set else "converter input or output (current not known)")
                )
            else:
                cls, conf, why = "GENERAL", 0.5, "no rule"
            out[net] = {"class": claim(cls, MOTIF, conf, ref=why), "rail": claim(rail, MOTIF, 0.85, ref="net facts")}
        return out

    @staticmethod
    def _pair_kind_from_name(name: str, nc_name: str = "") -> str | None:
        blob = f"{nc_name} {name}".upper()
        if "USB" in blob:
            return "usb"
        if "PCIE" in blob:
            return "pcie"
        if "SATA" in blob:
            return "sata"
        if "HDMI" in blob or "TMDS" in blob:
            return "hdmi"
        if "MIPI" in blob or "CSI" in blob or "DSI" in blob:
            return "mipi"
        if "ETH" in blob or "MDI" in blob:
            return "ethernet"
        if "LVDS" in blob:
            return "lvds"
        if "CAN" in blob or "RS485" in blob:
            return "can"
        if "RF" in blob or "BALUN" in blob or "MIX" in blob or "TXIF" in blob or "RXIF" in blob:
            return "rf"
        if "DIFF" in nc_name.upper():
            return "other"
        return None

    def pairs(self, board: Board) -> list[dict]:
        out = []
        net_to_nc, _ = self._netclass_map()
        for dp in board.diff_pairs:
            pos, neg = (self._pair_leg(net) for net in (dp.positive, dp.negative))
            if pos and neg and pos.chip == neg.chip and pos.series_roles == neg.series_roles:
                pp, pn = pos.function, neg.function
                if (pos.connector is None and neg.connector is None and pos.series_refs == neg.series_refs
                        and pos.series_roles == ("coupling_cap",)
                        and re.fullmatch(r"C\d+\+", pp) and pn.split("/")[0] == pp[:-1] + "-"):
                    continue  # One flying capacitor bridges both charge-pump terminals.
                if pos.connector and pos.connector == neg.connector and set(pos.series_refs).isdisjoint(neg.series_refs):
                    kind = self._pair_interface(dp.positive, pp, pn, pos.series_roles)
                    if kind:
                        out.append(claim({"positive": dp.positive, "negative": dp.negative, "kind": kind,
                                          "routing_eligible": False}, "board", 0.85,
                                         ref="two independent legs with matching interface endpoints",
                                         detail=f"{pos.chip} and {pos.connector}; {pp or 'unnamed'} / {pn or 'unnamed'}"))
                        continue
            nc_pos = net_to_nc.get(dp.positive)
            nc_neg = net_to_nc.get(dp.negative)
            nc_name = nc_pos.name if (nc_pos is not None and nc_neg is not None and nc_pos.name == nc_neg.name) else ""
            pins = [fn(p) for n in (dp.positive, dp.negative) for _r, p in self.f.on_net.get(n, ())]
            libs = [self.f.fp[r].lib_id.upper() for n in (dp.positive, dp.negative) for r, _p in self.f.on_net.get(n, ())]
            usb = any(re.search(r"(D[+-]|DP|DM|USB)", p) for p in pins) or any("USB" in lib for lib in libs)
            if usb:
                out.append(claim({"positive": dp.positive, "negative": dp.negative, "kind": "usb"},
                                 MOTIF, 0.95, ref="net name pattern + USB pins"))
            elif nc_name and (self._NC_DIFF.search(nc_name) or self._NC_RF.search(nc_name)):
                kind = self._pair_kind_from_name(dp.positive, nc_name) or "other"
                out.append(claim({"positive": dp.positive, "negative": dp.negative, "kind": kind},
                                 "board", 0.85, ref=f"board netclass {nc_name}"))
            else:
                out.append(claim({"positive": dp.positive, "negative": dp.negative, "kind": "other"},
                                 MOTIF, 0.5, ref="net name pattern"))
        return out

    def _pair_leg(self, net: str) -> _PairLeg | None:
        """Find a unique IC through unbranched two-terminal series elements."""
        if self.f.is_rail(net):
            return None
        local = self.f.on_net.get(net, [])
        for direction in (local, list(reversed(local))):
            if len(direction) != 2:
                break
            ref, pad = direction[0]
            remote, other = direction[1]
            roles, refs, seen = [], [], {net}
            while self.parts[remote]["role"]["value"] in ("coupling_cap", "series_resistor"):
                fp = self.f.fp[remote]
                remaining = {p.net for p in fp.pads if p.net and p.net not in seen}
                if len(fp.pads) != 2 or len(remaining) != 1:
                    break
                nxt = remaining.pop()
                if self.f.is_rail(nxt):
                    break
                roles.append(self.parts[remote]["role"]["value"])
                refs.append(remote)
                seen.add(nxt)
                peers = [(r, p) for r, p in self.f.on_net[nxt] if r != remote]
                if len(peers) != 1:
                    break
                remote, other = peers[0]
            if self.f.kind[ref] == "ic" and self.f.kind[remote] == "connector":
                return _PairLeg(ref, fn(pad), tuple(roles), tuple(refs), remote)
            if self.f.kind[ref] == "connector" and self.f.kind[remote] == "ic":
                return _PairLeg(remote, fn(other), tuple(reversed(roles)), tuple(reversed(refs)), ref)
            if self.f.kind[ref] == "ic" and remote == ref and refs:
                return _PairLeg(ref, fn(pad), tuple(roles), tuple(refs), None)
        return None

    @staticmethod
    def _pair_interface(net: str, pos: str, neg: str, series: tuple[str, ...]) -> str | None:
        if re.fullmatch(r"(?:ETH_)?(?:PHY_)?(?:RX|TX)P", pos) and neg == pos[:-1] + "N":
            return "ethernet" if "ETH" in pos or "ETH" in net.upper() else None
        if re.fullmatch(r"(?:CODEC_)?MIC\d+P", pos) and neg == pos[:-1] + "N" and "coupling_cap" in series:
            return "analog_audio"
        name = net.upper().split("/")[-1]
        if re.fullmatch(r"(?:MIPI|CSI|DSI)\d*_?(?:CLK|D\d+)_?P", name):
            return "mipi"
        return None

    def blocks(self) -> list[dict]:
        groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        anchors: dict[tuple[str, str], str | None] = {}
        for ref, part in self.parts.items():
            role = part["role"]["value"]
            tgt = part.get("target", {}).get("value") or {}
            t = tgt.get("ref")
            kind = {"decap": "decap_group", "crystal": "crystal", "crystal_load_cap": "crystal", "crystal_aux": "crystal",
                    "converter_inductor": "converter", "converter_diode": "converter", "converter_control": "converter",
                    "esd": "esd_port", "led_resistor": "led"}.get(role)
            if role in ("regulator_input_cap", "regulator_output_cap") and t in self.regs:
                kind = "converter" if self.regs[t].role == "converter_ic" else "linear_regulator"
            if not kind or not t:
                continue
            groups[(kind, t)].append(ref)
            anchors[(kind, t)] = t
        out = []
        for (kind, t), members in sorted(groups.items(), key=lambda kv: (kv[0][0], natural_key(kv[0][1]))):
            out.append(claim({"name": f"{kind}:{t}", "kind": kind, "anchor": anchors[(kind, t)],
                              "members": sorted({t, *members}, key=natural_key)}, MOTIF, 0.8, ref="grouped by target"))
        return out

    def kelvin_and_power_topology(self) -> tuple[set[str], set[str], list[dict]]:
        """Structurally infer 4-terminal Kelvin shunts and high-current power-switch trunks.

        Operates purely on pad/netlist topology (never component names):
        - Any 4-pad resistor (R/RS/SH) whose 2 private low-fanout nets connect directly to
          a sense IC emits Kelvin SENSITIVE_ANALOG nets, exact pin_affinities, and classifies
          its remaining non-ground heavy nets as POWER_HIGH_CURRENT.
        - Any power semiconductor (Q with power package or large pad >= 10 mm^2) sharing a
          non-ground net with a terminal/fuse/shunt/inductor marks that trunk POWER_HIGH_CURRENT.
        """
        from ..eval.emc_safety import (
            _POWER_SEMI_PKG_RE,
            _POWER_SHUNT_RE,
            is_terminal_block,
        )

        kelvin_nets: set[str] = set()
        power_trunks: set[str] = set()
        pin_affinities: list[dict] = []
        seen_pa: set[tuple[str, str]] = set()
        board = self.f.board
        by_ref = {fp.ref: fp for fp in board.footprints}

        # Map each net -> list of (ref, pad_number, pad)
        net_pad_refs: dict[str, list[tuple[str, str, object]]] = defaultdict(list)
        for fp in board.footprints:
            for pad in fp.pads:
                if pad.net:
                    net_pad_refs[pad.net].append((fp.ref, str(pad.number), pad))

        # 1. Structural 4-terminal Kelvin shunt detection
        shunt_refs: set[str] = set()
        for fp in sorted(board.footprints, key=lambda f: natural_key(f.ref)):
            if fp.prefix not in ("R", "RS", "SH"):
                continue
            desc = f"{fp.value} {fp.lib_id} {fp.description}"
            is_4t = len(fp.pads) == 4 and len({p.net for p in fp.pads if p.net}) >= 3
            if not (is_4t or bool(_POWER_SHUNT_RE.search(desc))):
                continue
            shunt_refs.add(fp.ref)
            if not is_4t:
                continue
            # Identify private 2-to-3-part sense nets connected to a single IC
            ic_sense_pairs: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
            for pad in fp.pads:
                net = pad.net
                if not net or net in self.f.grounds:
                    continue
                other_refs = {r for r, _pn, _p in net_pad_refs[net] if r != fp.ref}
                if 1 <= len(other_refs) <= 2:
                    for oref in sorted(other_refs, key=natural_key):
                        ofp = by_ref.get(oref)
                        if ofp is not None and ofp.prefix in ("U", "IC") and 4 <= len(ofp.pads) <= 32:
                            ic_pads = [pn for r, pn, _p in net_pad_refs[net] if r == oref]
                            if len(ic_pads) == 1:
                                ic_sense_pairs[oref].append((net, str(pad.number), ic_pads[0]))
            sense_nets_here: set[str] = set()
            for oref, pairs in sorted(ic_sense_pairs.items(), key=lambda kv: natural_key(kv[0])):
                if len(pairs) == 2:
                    for net, sp_num, ic_pnum in pairs:
                        kelvin_nets.add(net)
                        sense_nets_here.add(net)
                        pa_a, pa_b = f"{fp.ref}.{sp_num}", f"{oref}.{ic_pnum}"
                        pk = (min(pa_a, pa_b), max(pa_a, pa_b))
                        if pk not in seen_pa:
                            seen_pa.add(pk)
                            pin_affinities.append(
                                claim(
                                    {"pin_a": pa_a, "pin_b": pa_b, "weight": 5.0, "reason": "4-terminal Kelvin sense pair"},
                                    MOTIF,
                                    0.85,
                                    ref=f"4-terminal Kelvin shunt {fp.ref} -> {oref}",
                                )
                            )
            # Non-sense, non-ground pads on the 4-terminal shunt carry high current
            for pad in fp.pads:
                net = pad.net
                if net and net not in self.f.grounds and net not in sense_nets_here:
                    power_trunks.add(net)

        # 2. High-current power-switch trunks (Q -> shunt / fuse / terminal block / inductor)
        heavy_partner_refs = set(shunt_refs)
        for fp in board.footprints:
            if (
                fp.prefix in ("F", "L", "T", "TR")
                or is_terminal_block(fp)
                or (
                    fp.prefix in ("J", "TB")
                    and any(p.drill and max(float(p.drill[0]), float(p.drill[1])) >= 1.2 for p in fp.pads)
                )
            ):
                heavy_partner_refs.add(fp.ref)

        for fp in sorted(board.footprints, key=lambda f: natural_key(f.ref)):
            if fp.prefix != "Q":
                continue
            desc = f"{fp.value} {fp.lib_id}"
            max_pad_area = max((float(p.size[0]) * float(p.size[1]) for p in fp.pads), default=0.0)
            if not (_POWER_SEMI_PKG_RE.search(desc) or max_pad_area >= 10.0):
                continue
            for net in sorted(fp.nets, key=natural_key):
                if not net or net in self.f.grounds or net in kelvin_nets:
                    continue
                partners = {r for r, _pn, _p in net_pad_refs[net] if r != fp.ref}
                if partners & heavy_partner_refs:
                    power_trunks.add(net)

        return kelvin_nets, power_trunks, pin_affinities

    def chains(self) -> list[dict]:
        """Extract clean directed series signal/power chains (>= 3 parts) from 2-part net hops."""
        board = self.f.board
        by_ref = {fp.ref: fp for fp in board.footprints}
        adj: dict[str, set[str]] = defaultdict(set)
        shunt_tee_roles = frozenset({"decap", "bulk_cap", "esd", "test_point", "crystal_load_cap"})
        for net, refs in self.f.on_net.items():
            if net in self.f.grounds or net in self.f.rails:
                continue
            rset = {item[0] if isinstance(item, tuple) else item for item in refs}
            # Allow a parallel ESD/TVS/decap/MOV tee to hang off a 2-part series hop without breaking the chain
            non_tee = sorted(
                (
                    r for r in rset
                    if ((self.parts.get(r) or {}).get("role") or {}).get("value") not in shunt_tee_roles
                    and not (by_ref.get(r) is not None and by_ref[r].prefix in ("RV", "TP"))
                ),
                key=natural_key,
            )
            if len(non_tee) == 2:
                a, b = non_tee
                adj[a].add(b)
                adj[b].add(a)

        def _is_endpoint(ref: str) -> bool:
            role = ((self.parts.get(ref) or {}).get("role") or {}).get("value") or ""
            fp = by_ref.get(ref)
            if fp is None:
                return False
            return role in ("connector", "ic", "converter_ic", "linear_regulator", "power_switch") or len(fp.pads) >= 4

        def _is_series_link(ref: str) -> bool:
            role = ((self.parts.get(ref) or {}).get("role") or {}).get("value") or ""
            fp = by_ref.get(ref)
            if fp is None:
                return False
            if role in ("decap", "bulk_cap", "crystal", "crystal_load_cap"):
                return False
            return len(fp.pads) == 2 or fp.prefix in ("F", "R", "RS", "L", "FB", "D")

        chains_out: list[dict] = []
        seen_seq: set[tuple[str, ...]] = set()
        for start in sorted(by_ref, key=natural_key):
            if not _is_endpoint(start):
                continue
            for nxt in sorted(adj.get(start, ()), key=natural_key):
                if not _is_series_link(nxt):
                    continue
                seq = [start, nxt]
                prev, cur = start, nxt
                while len(seq) < 6:
                    cands = [nb for nb in sorted(adj.get(cur, ()), key=natural_key) if nb != prev and nb not in seq]
                    if len(cands) != 1:
                        break
                    nb = cands[0]
                    seq.append(nb)
                    if _is_endpoint(nb):
                        break
                    if not _is_series_link(nb):
                        break
                    prev, cur = cur, nb
                if len(seq) >= 3 and _is_endpoint(seq[-1]) and seq[0] != seq[-1]:
                    canon_seq = tuple(seq) if natural_key(seq[0]) <= natural_key(seq[-1]) else tuple(reversed(seq))
                    if canon_seq not in seen_seq:
                        seen_seq.add(canon_seq)
                        cname = f"series_{canon_seq[0]}_{canon_seq[-1]}"
                        chains_out.append(
                            claim(
                                {"name": cname, "refs": list(canon_seq), "weight": 2.0},
                                MOTIF,
                                0.75,
                                ref="2-pin series signal/power chain from netlist",
                            )
                        )
        return chains_out[:24]


def _parse_ohms(value: str) -> float | None:
    m = re.match(r"^\s*(\d+(?:[.,]\d+)?)\s*([RkKmM]?)(\d*)", value)
    if not m:
        return None
    num = float(m.group(1).replace(",", ".") + (("." + m.group(3)) if m.group(3) and m.group(2) else ""))
    return num * {"": 1, "R": 1, "k": 1e3, "K": 1e3, "m": 1e-3, "M": 1e6}[m.group(2)]


def _infer_power_w(board: Board, parts: dict[str, dict]) -> dict[str, dict]:
    """Advisory baseline power dissipation (W) flagged uncertain (conf=0.45) for datasheet confirmation (P5)."""
    from ..eval.emc_safety import classify_instrumentation_thermal_parts

    _analog, hot_refs = classify_instrumentation_thermal_parts(board, {"parts": parts})
    if not hot_refs:
        return {}
    by_ref = {fp.ref: fp for fp in board.footprints}
    out: dict[str, dict] = {}
    for ref in sorted(hot_refs, key=natural_key):
        fp = by_ref.get(ref)
        if fp is None:
            continue
        if fp.prefix == "Q":
            out[ref] = claim(0.65, MOTIF, 0.45, ref="unverified power transistor estimate (confirm from datasheet)")
        elif fp.prefix in ("T", "TR", "BR"):
            out[ref] = claim(1.0, MOTIF, 0.45, ref="unverified magnetic/rectifier estimate (confirm from datasheet)")
        elif fp.prefix in ("R", "RS", "SH"):
            out[ref] = claim(0.5, MOTIF, 0.45, ref="unverified power shunt estimate (confirm from I^2*R)")
        else:
            out[ref] = claim(0.75, MOTIF, 0.45, ref="unverified converter estimate (confirm from datasheet)")
    return out


def draft(board: Board) -> dict:
    """Intent drafted from netlist and schematic evidence, with unresolved questions."""
    inf = Inference(board)
    inf.run()
    pair_claims = inf.pairs(board)
    kelvin_nets, power_trunks, pin_affs = inf.kelvin_and_power_topology()
    chain_claims = inf.chains()
    intent = {
        "schema": model.SCHEMA, "schema_version": model.SCHEMA_VERSION,
        "board": {"name": board.name, "sha256": board.source.get("sha256") or (
                      sha256_file(board.source["path"]) if board.source.get("path") else "0" * 64),
                  "path": board.source.get("path", "")},
        "policies": {"side_policy": claim("expert", "board", 0.9, ref="default: keep every part's side (P2)"),
                     "stackup": claim(board.stackup.policy, "board", 0.9, ref="stackup policy from the board (S0)")},
        "parts": inf.parts,
        "nets": inf.nets(pair_claims, kelvin_nets=kelvin_nets, power_trunk_nets=power_trunks),
        "diff_pairs": pair_claims,
        "blocks": inf.blocks(),
        "power_w": _infer_power_w(board, inf.parts),
    }
    if pin_affs:
        intent["pin_affinities"] = pin_affs
    if chain_claims:
        intent["chains"] = chain_claims
    intent["questions"] = questions(intent)
    return intent


def questions(intent: dict) -> list[dict]:
    """Uncertain claims, critical ones first: what the client model (with datasheets) or the user should settle."""
    out = []
    for ref, part in intent["parts"].items():
        role = part["role"]["value"]
        target = part.get("target")
        tv = target["value"] if target else {}
        crit = model.is_critical(role, model.role_of(intent, tv.get("ref") or "") if tv else None)
        if model.is_uncertain(part["role"]):
            out.append({"ref": ref, "about": "role", "draft": role, "critical": crit,
                        "why": part["role"]["source"].get("ref", "")})
        elif target and (model.is_uncertain(target) or (tv.get("ref") is None and tv.get("scope") != "rail")):
            out.append({"ref": ref, "about": "target", "draft": role, "critical": crit,
                        "candidates": tv.get("candidates", []), "net": tv.get("net"),
                        "why": target["source"].get("ref", "")})
    for ref, pw_claim in (intent.get("power_w") or {}).items():
        if model.is_uncertain(pw_claim):
            out.append({"ref": ref, "about": "power_w", "draft": pw_claim.get("value"), "critical": False,
                        "why": pw_claim.get("source", {}).get("ref", "confirm power dissipation from datasheet")})
    for pair in intent.get("diff_pairs", []):
        if model.is_uncertain(pair):
            out.append({"pair": [pair["value"]["positive"], pair["value"]["negative"]], "about": "diff_pair",
                        "critical": True, "why": pair["source"].get("ref", "")})
    return sorted(out, key=lambda q: (not q["critical"], natural_key(q.get("ref", "~"))))
