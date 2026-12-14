# SPDX-License-Identifier: MIT
"""Unit tests for Wave 2 hierarchical floorplan rooms, adaptive IC escape aprons, and Rust hard DomainTerm."""

from __future__ import annotations

from eda_agent.placer.intent import infer, model, validate
from eda_agent.placer.ir import (
    Board,
    CopperLayer,
    Courtyard,
    Footprint,
    Net,
    NetClass,
    Outline,
    Pad,
)
from eda_agent.placer.place import rooms
from shapely.geometry import Polygon


def _rect_poly(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _qfn_pads(n_per_side: int, pitch: float, net_prefix: str) -> list[Pad]:
    pads: list[Pad] = []
    half = 0.5 * (n_per_side - 1) * pitch
    edge = half + 0.7
    idx = 1
    for side in range(4):
        for k in range(n_per_side):
            off = -half + k * pitch
            if side == 0:
                lx, ly = -edge, off
            elif side == 1:
                lx, ly = off, edge
            elif side == 2:
                lx, ly = edge, -off
            else:
                lx, ly = -off, -edge
            pads.append(
                Pad(
                    number=str(idx),
                    net=f"{net_prefix}_{idx}",
                    local=(round(lx, 4), round(ly, 4)),
                    size=(0.25, 0.55),
                    layers=("F.Cu",),
                )
            )
            idx += 1
    return pads


def _make_ic(
    ref: str,
    value: str,
    x: float,
    y: float,
    n_per_side: int,
    *,
    pitch: float = 0.5,
    sheet: str = "",
    nets: list[str] | None = None,
    locked: bool = False,
) -> Footprint:
    pads = _qfn_pads(n_per_side, pitch, f"N_{ref}")
    if nets:
        for i, n in enumerate(nets[: len(pads)]):
            pads[i].net = n
    half = 0.5 * (n_per_side - 1) * pitch + 1.1
    return Footprint(
        ref=ref,
        value=value,
        lib_id=f"Package_DFN_QFN:QFN-{4 * n_per_side}",
        x=x,
        y=y,
        rotation=0.0,
        side="F",
        locked=locked,
        sheet=sheet,
        pads=pads,
        courtyard=Courtyard(source="file", polygons=[_rect_poly(-half, -half, half, half)]),
    )


def _make_passive(
    ref: str,
    x: float,
    y: float,
    net_a: str,
    net_b: str = "GND",
    *,
    sheet: str = "",
    half: float = 0.75,
) -> Footprint:
    return Footprint(
        ref=ref,
        value="100nF",
        lib_id="Capacitor_SMD:C_0603",
        x=x,
        y=y,
        rotation=0.0,
        side="F",
        locked=False,
        sheet=sheet,
        pads=[
            Pad(number="1", net=net_a, local=(-0.5, 0.0), size=(0.5, 0.5), layers=("F.Cu",)),
            Pad(number="2", net=net_b, local=(0.5, 0.0), size=(0.5, 0.5), layers=("F.Cu",)),
        ],
        courtyard=Courtyard(source="file", polygons=[_rect_poly(-half, -half * 0.7, half, half * 0.7)]),
    )


def _make_board(
    name: str,
    footprints: list[Footprint],
    outline_pts: list[tuple[float, float]] | None = None,
) -> Board:
    pts = outline_pts or _rect_poly(0.0, 0.0, 80.0, 48.0)
    poly = Polygon(pts)
    net_pads: dict[str, list[tuple[str, str]]] = {}
    for fp in footprints:
        for p in fp.pads:
            if p.net:
                net_pads.setdefault(p.net, []).append((fp.ref, p.number))
    return Board(
        name=name,
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0, "signal"),
            CopperLayer("In1.Cu", "In1.Cu", 1, "ground"),
            CopperLayer("In2.Cu", "In2.Cu", 2, "power"),
            CopperLayer("B.Cu", "B.Cu", 3, "signal"),
        ],
        outline=[Outline(outer=pts)],
        board_area_mm2=float(poly.area),
        rules={"min_clearance": 0.15, "copper_edge_clearance": 0.3},
        netclasses=[NetClass("Default", 0.15, 0.2, 0.45, 0.2)],
        nets=[Net(name=n, pads=plist, netclass="Default") for n, plist in sorted(net_pads.items())],
        footprints=footprints,
    )


def test_intent_rooms_schema_law_p1_and_p7_canonical_hash() -> None:
    fps = [
        _make_ic("U1", "ADF4158", 20.0, 20.0, 4),
        _make_ic("U2", "TPS54331", 50.0, 20.0, 4),
        _make_passive("C1", 18.0, 20.0, "N_U1_1"),
        _make_passive("C2", 22.0, 20.0, "N_U1_2"),
        _make_passive("L1", 52.0, 20.0, "N_U2_1"),
    ]
    board = _make_board("room_test", fps)
    room_a = model.claim(
        {
            "name": "rf_stage",
            "domain": "rf",
            "members": ["C2", "U1", "C1"],
            "edge_affinity": "west",
            "boundary_mode": "rigid",
            "isolation_mm": 2.0,
            "max_density": 0.45,
        },
        "user",
        1.0,
        detail="RF isolation",
        confirmed=True,
    )
    room_b = model.claim(
        {
            "name": "power_buck",
            "domain": "power_switching",
            "members": ["L1", "U2"],
            "boundary_mode": "elastic",
        },
        "user",
        1.0,
        detail="Switching converter room",
    )
    iso_1 = model.claim(
        {"room_a": "power_buck", "room_b": "rf_stage", "min_mm": 2.5},
        "user",
        1.0,
        detail="Keep buck noise away from RF",
    )
    iso_2 = model.claim(
        {"room_a": "rf_stage", "room_b": "power_buck", "min_mm": 2.5},
        "user",
        1.0,
        detail="Keep buck noise away from RF",
    )

    intent_1 = infer.draft(board)
    intent_1["rooms"] = [room_b, room_a]
    intent_1["rooms_inter_isolation"] = [iso_1]

    intent_2 = infer.draft(board)
    intent_2["rooms"] = [
        model.claim(
            {
                "name": "rf_stage",
                "domain": "rf",
                "members": ["C1", "C2", "U1"],
                "edge_affinity": "west",
                "boundary_mode": "rigid",
                "isolation_mm": 2.0,
                "max_density": 0.45,
            },
            "user",
            1.0,
            detail="RF isolation",
            confirmed=True,
        ),
        room_b,
    ]
    intent_2["rooms_inter_isolation"] = [iso_2]

    # Schema passes cleanly
    v1 = validate.validate(intent_1, board)
    v2 = validate.validate(intent_2, board)
    assert v1["valid"], v1["errors"]
    assert v2["valid"], v2["errors"]

    # Law P7: canonical form and hash are invariant to list/pair/member ordering
    c1 = model.canonical(intent_1)
    c2 = model.canonical(intent_2)
    assert c1 == c2
    assert model.intent_hash(intent_1) == model.intent_hash(intent_2)
    assert c1["rooms"][0]["value"]["name"] == "power_buck"
    assert c1["rooms"][1]["value"]["members"] == ["C1", "C2", "U1"]
    assert c1["rooms_inter_isolation"][0]["value"]["room_a"] == "power_buck"
    assert c1["rooms_inter_isolation"][0]["value"]["room_b"] == "rf_stage"

    # Law P1: raw coordinate properties must be rejected by schema
    bad = infer.draft(board)
    bad["rooms"] = [
        model.claim(
            {
                "name": "illegal_coords",
                "domain": "rf",
                "polygon": [[0, 0], [10, 0], [10, 10]],
            },
            "user",
            1.0,
            detail="Should fail Law P1",
        )
    ]
    v_bad = validate.validate(bad, board)
    assert not v_bad["valid"]
    assert any("additional" in err.lower() or "polygon" in err.lower() for err in v_bad["errors"])


def test_rust_domain_term_hard_boundary_enforced() -> None:
    from placer_core import PlacementProblem

    outer = [[(0.0, 0.0), (60.0, 0.0), (60.0, 40.0), (0.0, 40.0)]]
    parts = [
        (-1.5, -1.5, 1.5, 1.5, 0, False, True, 10.0, 20.0, 0),  # movable inside west room
        (-1.5, -1.5, 1.5, 1.5, 0, True, False, 52.0, 20.0, 0),  # fixed anchor on far east
    ]
    pins = [(0, 0.0, 0.0), (1, 0.0, 0.0)]
    nets = [([0, 1], 25.0, False)]  # huge pull toward east fixed part
    west_room = [[(1.0, 1.0), (22.0, 1.0), (22.0, 39.0), (1.0, 39.0)]]
    dterms = [(0, west_room, [], True, 20.0)]

    hard_pb = PlacementProblem(parts, pins, nets, outer, [], 0.05, 1.0, 0.0, domain_terms=dterms, domain_hard=[True])
    hard_pb.anneal(15_000, 7, 15.0, 0.05)
    x_h, y_h, _ = hard_pb.positions()[0]
    assert 1.0 <= x_h <= 22.0 and 1.0 <= y_h <= 39.0
    assert hard_pb.illegal_parts() == []

    # Manually placing part 0 outside hard room flags it illegal, while soft room keeps it legal
    hard_pb.set_positions([(40.0, 20.0, 0), (52.0, 20.0, 0)])
    assert hard_pb.illegal_parts() == [0]

    soft_pb = PlacementProblem(parts, pins, nets, outer, [], 0.05, 1.0, 0.0, domain_terms=dterms, domain_hard=[False])
    soft_pb.set_positions([(40.0, 20.0, 0), (52.0, 20.0, 0)])
    assert soft_pb.illegal_parts() == []


def test_rooms_multi_sheet_and_isolation_corridor() -> None:
    fps: list[Footprint] = []
    # Fixed SMA connector on west edge connected to RF sheet
    j_rf = Footprint(
        ref="J1",
        value="SMA",
        lib_id="Connector:SMA",
        x=3.0,
        y=24.0,
        rotation=0.0,
        side="F",
        locked=True,
        sheet="RF_FrontEnd",
        pads=[
            Pad(number="1", net="RF_IN", local=(0.0, 0.0), size=(1.0, 1.0), layers=("F.Cu",)),
            Pad(number="2", net="GND", local=(0.0, 2.0), size=(1.0, 1.0), layers=("F.Cu",)),
        ],
        courtyard=Courtyard(source="file", polygons=[_rect_poly(-2.5, -2.5, 2.5, 2.5)]),
    )
    fps.append(j_rf)
    u_rf = _make_ic("U1", "ADF4158", 20.0, 24.0, 5, sheet="RF_FrontEnd", nets=["RF_IN", "RF_LO", "SPI_CLK", "SPI_DATA"])
    fps.append(u_rf)
    for k in range(1, 14):
        fps.append(_make_passive(f"C{k}", 15.0 + k, 20.0, f"N_U1_{k}", sheet="RF_FrontEnd"))

    # Power_Buck sheet with fixed power header on east edge
    j_pwr = Footprint(
        ref="J2",
        value="PWR_IN",
        lib_id="Connector:Barrel",
        x=76.0,
        y=24.0,
        rotation=0.0,
        side="F",
        locked=True,
        sheet="Power_Buck",
        pads=[
            Pad(number="1", net="VIN_12V", local=(0.0, 0.0), size=(1.2, 1.2), layers=("F.Cu",)),
            Pad(number="2", net="GND", local=(0.0, 2.0), size=(1.2, 1.2), layers=("F.Cu",)),
        ],
        courtyard=Courtyard(source="file", polygons=[_rect_poly(-2.5, -2.5, 2.5, 2.5)]),
    )
    fps.append(j_pwr)
    u_pwr = _make_ic("U2", "TPS54331", 60.0, 24.0, 4, sheet="Power_Buck", nets=["VIN_12V", "SW_BUCK", "FB_BUCK"])
    fps.append(u_pwr)
    for k in range(1, 14):
        fps.append(_make_passive(f"R{k}", 55.0 + k, 28.0, "SW_BUCK" if k == 1 else f"N_U2_{k}", sheet="Power_Buck"))

    board = _make_board("rf_buck_sheets", fps)
    intent = infer.draft(board)
    intent["parts"]["U2"] = {"role": model.claim("converter_ic", "inferred", 0.95, detail="buck")}
    intent["nets"]["RF_IN"] = {"class": model.claim("RF", "inferred", 0.95, detail="sma")}
    intent["nets"]["SW_BUCK"] = {"class": model.claim("SW_NODE", "inferred", 0.95, detail="sw")}

    rp = rooms.plan(board, intent, {"J1", "J2"})
    assert rp is not None
    assert rp.source == "sheets"
    assert len(rp.rooms) == 2
    by_name = {rg.spec.name: rg for rg in rp.rooms}
    assert by_name["RF_FrontEnd"].spec.domain == "rf"
    assert by_name["Power_Buck"].spec.domain == "power_switching"
    assert by_name["RF_FrontEnd"].effective_mode == "rigid"
    # RF room sits west of Power_Buck room with an explicit isolation corridor (>= 1.8 mm)
    assert by_name["RF_FrontEnd"].polygon.centroid.x < by_name["Power_Buck"].polygon.centroid.x
    assert by_name["RF_FrontEnd"].polygon.distance(by_name["Power_Buck"].polygon) >= 1.8


def test_rooms_flat_schematic_one_sided_anchor_spectral_flow() -> None:
    """Flat schematic with one-sided west USB anchor recovers monotonic U1 -> U4 -> U5/U6 flow."""
    fps: list[Footprint] = []
    j_usb = Footprint(
        ref="J1",
        value="USB_C",
        lib_id="Connector:USB_C",
        x=4.0,
        y=24.0,
        rotation=0.0,
        side="F",
        locked=True,
        pads=[
            Pad(number="1", net="USB_DP", local=(0.0, -1.0), size=(0.8, 0.8), layers=("F.Cu",)),
            Pad(number="2", net="USB_DM", local=(0.0, 1.0), size=(0.8, 0.8), layers=("F.Cu",)),
        ],
        courtyard=Courtyard(source="file", polygons=[_rect_poly(-3.0, -3.5, 3.0, 3.5)]),
    )
    fps.append(j_usb)
    # 4 major digital ICs in a tree: J1 -- U1 -- U4 -- {U5, U6}
    bus_14 = [f"BUS14_{k}" for k in range(8)]
    bus_45 = [f"BUS45_{k}" for k in range(6)]
    bus_46 = [f"BUS46_{k}" for k in range(6)]
    fps.append(_make_ic("U1", "CY7C68013A", 40.0, 24.0, 8, nets=["USB_DP", "USB_DM", *bus_14]))
    fps.append(_make_ic("U4", "ICE40UP5K", 40.0, 24.0, 8, nets=[*bus_14, *bus_45, *bus_46]))
    fps.append(_make_ic("U5", "FXMA108", 40.0, 24.0, 6, nets=[*bus_45]))
    fps.append(_make_ic("U6", "FXMA108", 40.0, 24.0, 6, nets=[*bus_46]))

    # Local passives for each IC (no sheet metadata at all -> flat schematic, >=80 movable parts -> 4 rooms)
    for idx, (ic_ref, start_p) in enumerate([("U1", 11), ("U4", 21), ("U5", 7), ("U6", 7)]):
        for k in range(1, 21):
            p_num = start_p + (k % 10)
            fps.append(_make_passive(f"C{idx}_{k}", 40.0, 24.0, f"N_{ic_ref}_{p_num}"))

    board = _make_board("flat_glasgow_like", fps)
    rp = rooms.plan(board, infer.draft(board), {"J1"})
    assert rp is not None
    assert rp.source == "topology"
    by_name = {rg.spec.name: rg for rg in rp.rooms}
    assert {"room_U1", "room_U4", "room_U5", "room_U6"}.issubset(by_name)
    cx1 = by_name["room_U1"].polygon.centroid.x
    cx4 = by_name["room_U4"].polygon.centroid.x
    cx5 = by_name["room_U5"].polygon.centroid.x
    cx6 = by_name["room_U6"].polygon.centroid.x
    assert cx1 < cx4 < min(cx5, cx6)
    # Twin branches U5 and U6 separate vertically
    assert abs(by_name["room_U5"].polygon.centroid.y - by_name["room_U6"].polygon.centroid.y) >= 12.0


def test_rooms_concave_l_shaped_outline_clipping() -> None:
    l_outline = [(0.0, 0.0), (60.0, 0.0), (60.0, 20.0), (25.0, 20.0), (25.0, 55.0), (0.0, 55.0)]
    board_poly = Polygon(l_outline)
    fps: list[Footprint] = []
    for k in range(1, 16):
        fps.append(_make_passive(f"R{k}", 10.0, 10.0, f"NA_{k}", sheet="SheetA"))
        fps.append(_make_passive(f"C{k}", 10.0, 35.0, f"NB_{k}", sheet="SheetB"))
    board = _make_board("l_shape", fps, outline_pts=l_outline)
    rp = rooms.plan(board, infer.draft(board), set())
    assert rp is not None
    assert len(rp.rooms) == 2
    for rg in rp.rooms:
        assert board_poly.buffer(1e-3).covers(rg.polygon)
        assert rg.polygon.area > 50.0


def test_rooms_rigid_feasibility_relaxation_and_bridge_corridor() -> None:
    fps: list[Footprint] = []
    # Two sheets on a tight board; SheetA is explicitly rigid but has huge courtyards exceeding its area
    for k in range(1, 14):
        fps.append(_make_passive(f"R{k}", 10.0, 10.0, f"SA_{k}", sheet="SheetA", half=4.5))
        fps.append(_make_passive(f"C{k}", 30.0, 10.0, f"SB_{k}", sheet="SheetB", half=0.8))
    # Bridge IC with 4 pads touching SheetA and 4 pads touching SheetB
    bridge_ic = _make_ic(
        "U9", "ADUM3165", 20.0, 10.0, 2,
        sheet="SheetA",
        nets=["SA_1", "SA_2", "SA_3", "SA_4", "SB_1", "SB_2", "SB_3", "SB_4"],
    )
    fps.append(bridge_ic)
    board = _make_board("tight_relax", fps, outline_pts=_rect_poly(0.0, 0.0, 42.0, 24.0))
    intent = infer.draft(board)
    intent["rooms"] = [
        model.claim(
            {"name": "SheetA", "domain": "hv_mains", "sheet": "SheetA", "boundary_mode": "rigid"},
            "user",
            1.0,
            detail="Intent rigid room",
            confirmed=True,
        ),
        model.claim(
            {"name": "SheetB", "domain": "digital", "sheet": "SheetB", "boundary_mode": "elastic"},
            "user",
            1.0,
            detail="Digital room",
        ),
    ]
    rp = rooms.plan(board, intent, set())
    assert rp is not None
    by_name = {rg.spec.name: rg for rg in rp.rooms}
    assert by_name["SheetA"].effective_mode == "elastic"
    assert any("relaxed rigid room 'SheetA'" in w for w in rp.warnings)
    assert "U9" in rp.bridge_refs
    assert "U9" in rp.bridge_polys
    assert rp.bridge_polys["U9"].area >= 4.0


def test_adaptive_ic_escape_aprons_density_scaled() -> None:
    qfn_36 = _make_ic("U1", "MCU_QFN36", 20.0, 20.0, 9, pitch=0.5)
    qfn_20 = _make_ic("U2", "DAC_QFN20", 45.0, 20.0, 5, pitch=0.5)
    board = _make_board("apron_test", [qfn_36, qfn_20], outline_pts=_rect_poly(0.0, 0.0, 70.0, 45.0))
    aprons = rooms.compute_ic_escape_aprons(board, set())
    assert "U1" in aprons and 0.35 <= aprons["U1"] <= 0.48
    assert "U2" in aprons and 0.30 <= aprons["U2"] <= 0.45

    # Reserved ICs must not get double-inflated
    aprons_res = rooms.compute_ic_escape_aprons(board, set(), reserved_refs={"U1"})
    assert "U1" not in aprons_res
    assert "U2" in aprons_res

    # Ultra-dense board (util >= 0.72) must skip aprons cleanly
    tiny_board = _make_board("apron_dense", [qfn_36, qfn_20], outline_pts=_rect_poly(0.0, 0.0, 8.0, 8.0))
    assert rooms.compute_ic_escape_aprons(tiny_board, set()) == {}


def test_pipeline_solve_with_rooms_and_svg_overlay() -> None:
    from eda_agent.placer import render
    from eda_agent.placer.place import decap, pipeline, problem

    fps: list[Footprint] = []
    j_rf = Footprint(
        ref="J1",
        value="SMA",
        lib_id="Connector:SMA",
        x=3.0,
        y=24.0,
        rotation=0.0,
        side="F",
        locked=True,
        sheet="RF_FrontEnd",
        pads=[
            Pad(number="1", net="RF_IN", local=(0.0, 0.0), size=(1.0, 1.0), layers=("F.Cu",)),
            Pad(number="2", net="GND", local=(0.0, 2.0), size=(1.0, 1.0), layers=("F.Cu",)),
        ],
        courtyard=Courtyard(source="file", polygons=[_rect_poly(-2.5, -2.5, 2.5, 2.5)]),
    )
    fps.append(j_rf)
    fps.append(_make_ic("U1", "ADF4158", 22.0, 24.0, 5, sheet="RF_FrontEnd", nets=["RF_IN", "RF_LO", "SPI_CLK"]))
    for k in range(1, 14):
        fps.append(_make_passive(f"C{k}", 16.0 + k, 18.0, f"N_U1_{k}", sheet="RF_FrontEnd"))

    j_pwr = Footprint(
        ref="J2",
        value="PWR_IN",
        lib_id="Connector:Barrel",
        x=76.0,
        y=24.0,
        rotation=0.0,
        side="F",
        locked=True,
        sheet="Power_Buck",
        pads=[
            Pad(number="1", net="VIN_12V", local=(0.0, 0.0), size=(1.2, 1.2), layers=("F.Cu",)),
            Pad(number="2", net="GND", local=(0.0, 2.0), size=(1.2, 1.2), layers=("F.Cu",)),
        ],
        courtyard=Courtyard(source="file", polygons=[_rect_poly(-2.5, -2.5, 2.5, 2.5)]),
    )
    fps.append(j_pwr)
    fps.append(_make_ic("U2", "TPS54331", 58.0, 24.0, 4, sheet="Power_Buck", nets=["VIN_12V", "SW_BUCK", "FB_BUCK"]))
    for k in range(1, 14):
        fps.append(_make_passive(f"R{k}", 54.0 + k, 30.0, "SW_BUCK" if k == 1 else f"N_U2_{k}", sheet="Power_Buck"))

    board = _make_board("pipe_rooms_test", fps)
    intent = infer.draft(board)
    intent["parts"]["U2"] = {"role": model.claim("converter_ic", "inferred", 0.95, detail="buck")}
    intent["nets"]["RF_IN"] = {"class": model.claim("RF", "inferred", 0.95, detail="sma")}
    intent["nets"]["SW_BUCK"] = {"class": model.claim("SW_NODE", "inferred", 0.95, detail="sw")}

    # 1. problem.build forwards domain_hard & ic_aprons cleanly
    fixed = set(problem.fixed_parts(board, intent))
    rp = rooms.plan(board, intent, fixed)
    assert rp is not None
    pb = problem.build(board, intent=intent, floorplan=True, reserve=False, room_plan=rp)
    assert len(pb.domain_terms) == len(pb.domain_hard)
    assert any(pb.domain_hard)

    # 2. pipeline.solve with floorplan_rooms="on" produces 0 legality violations and rooms summary
    placed, info = pipeline.solve(
        board,
        mode="sa_only",
        seed=0,
        intent=intent,
        floorplan=True,
        parallel=False,
        restarts=1,
        floorplan_rooms="on",
    )
    assert info["strict_violations"] == 0
    assert info["illegal_after_s5"] == []
    assert info["floorplan"]["selected_variant"] in ("rooms", "rooms_reserve")
    rm_summary = info["floorplan"]["rooms"]
    assert rm_summary is not None and rm_summary["room_count"] == 2

    # 3. RF room U1 sits cleanly west of Power_Buck U2
    assert placed.fp("U1").x < placed.fp("U2").x

    # 4. decap._make_room_guard rejects moving a passive inside an IC's adaptive escape apron
    guard = decap._make_room_guard(placed, rp)
    assert guard is not None
    c1 = placed.fp("C1")
    u1 = placed.fp("U1")
    orig_xy = (c1.x, c1.y)
    c1.x, c1.y = u1.x, u1.y
    assert guard(placed, (c1,)) is False
    c1.x, c1.y = orig_xy

    # 5. render.svg includes room polygons and labels when rooms overlay is passed
    svg_txt = render.svg(placed, rooms=rm_summary["rooms"])
    assert "room-poly" in svg_txt
    assert "RF_FrontEnd" in svg_txt
    assert "Power_Buck" in svg_txt

    # 6. normalize_strategy validates floorplan_rooms
    assert pipeline.normalize_strategy({"floorplan_rooms": "off"})["floorplan_rooms"] == "off"
    assert pipeline.normalize_strategy({"floorplan_rooms": "on"})["floorplan_rooms"] == "on"
