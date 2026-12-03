# SPDX-License-Identifier: MIT
"""Unit tests for off-board edge-interface anchoring and non-convex split-ground plane domains."""

from __future__ import annotations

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
from eda_agent.placer.place import domains, mechanical, pipeline, problem
from shapely.geometry import Point, Polygon


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _fp(
    ref: str,
    x: float,
    y: float,
    pads: list[tuple[str, str, float, float]],
    *,
    lib_id: str = "Test:Part",
    value: str | None = None,
    locked: bool = False,
    half: float = 1.0,
) -> Footprint:
    return Footprint(
        ref=ref,
        value=value or ref,
        lib_id=lib_id,
        x=x,
        y=y,
        rotation=0.0,
        side="F",
        locked=locked,
        pads=[
            Pad(number=num, net=net, local=(lx, ly), size=(0.8, 0.8), layers=("F.Cu",))
            for num, net, lx, ly in pads
        ],
        courtyard=Courtyard(source="file", polygons=[_rect(-half, -half, half, half)]),
    )


def test_edge_interface_anchors_solderwire_fuseholder_and_edge_idc_header() -> None:
    board = Board(
        name="edge_if_test",
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0, "signal"),
            CopperLayer("B.Cu", "B.Cu", 31, "signal"),
        ],
        outline=[Outline(outer=_rect(0.0, 0.0, 80.0, 60.0))],
        board_area_mm2=4800.0,
        rules={"min_clearance": 0.15},
        netclasses=[NetClass("Default", 0.15, 0.25, 0.6, 0.3)],
        nets=[Net("VBUS", "Default", 2), Net("SIG", "Default", 2), Net("GND", "Default", 2)],
        footprints=[
            _fp(
                "J2", 75.5, 10.0, [("1", "VBUS", 0.0, 0.0)],
                lib_id="Connector_Wire:SolderWire-2.5sqmm_1x01_D2.4mm_OD3.6mm",
                value="PSU+48", half=1.8,
            ),
            _fp(
                "F1", 72.0, 25.0, [("1", "VBUS", -2.0, 0.0), ("2", "SIG", 2.0, 0.0)],
                lib_id="Fuse:FuseHolder_Blade_ATO_Littelfuse_FLR_178.6165",
                value="15A ATO", half=3.0,
            ),
            _fp(
                "J6", 4.5, 30.0, [("1", "SIG", -0.5, 0.0), ("2", "GND", 0.5, 0.0)],
                lib_id="Connector_IDC:IDC-Header_2x08_P2.54mm_Vertical",
                value="IO_RIBBON", half=1.8,
            ),
            # Interior IDC header far from any edge must remain movable
            _fp(
                "J7", 40.0, 30.0, [("1", "SIG", -0.5, 0.0), ("2", "GND", 0.5, 0.0)],
                lib_id="Connector_IDC:IDC-Header_2x08_P2.54mm_Vertical",
                value="INTERNAL_HDR", half=1.8,
            ),
            # Ordinary interior pin header at 2.5mm from edge stays movable (margin=2mm unchanged)
            _fp(
                "J8", 3.5, 45.0, [("1", "SIG", -0.5, 0.0), ("2", "GND", 0.5, 0.0)],
                lib_id="Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
                value="DBG", half=1.0,
            ),
        ],
    )
    board.reindex()
    inv = {r["ref"]: r for r in mechanical.interface_inventory(board)}
    fx = problem.fixed_parts(board)

    assert inv["J2"]["kind"] == "terminal" and inv["J2"]["protected"] is True
    assert inv["F1"]["kind"] == "terminal" and inv["F1"]["protected"] is True
    assert inv["J6"]["kind"] == "idc_header" and inv["J6"]["protected"] is True
    assert inv["J7"]["protected"] is False
    assert inv["J8"]["protected"] is False

    assert {"J2", "F1", "J6"} <= set(fx)
    assert "J7" not in fx
    assert "J8" not in fx


def _split_ground_board() -> Board:
    """4-layer board with L-shaped DGND, nested AGND pocket, and right-side PGND on In1.Cu."""
    dgnd_ring = [(0.0, 0.0), (45.0, 0.0), (45.0, 20.0), (18.0, 20.0), (18.0, 60.0), (0.0, 60.0)]
    agnd_ring = [(20.0, 22.0), (48.0, 22.0), (48.0, 60.0), (20.0, 60.0)]
    pgnd_ring = [(50.0, 0.0), (80.0, 0.0), (80.0, 60.0), (50.0, 60.0)]

    board = Board(
        name="split_gnd_test",
        copper_layers=[
            CopperLayer("F.Cu", "F.Cu", 0, "signal"),
            CopperLayer("In1.Cu", "In1.Cu", 1, "power"),
            CopperLayer("In2.Cu", "In2.Cu", 2, "power"),
            CopperLayer("B.Cu", "B.Cu", 31, "signal"),
        ],
        outline=[Outline(outer=_rect(0.0, 0.0, 80.0, 60.0))],
        board_area_mm2=4800.0,
        rules={"min_clearance": 0.15, "copper_edge_clearance": 0.3},
        netclasses=[NetClass("Default", 0.15, 0.25, 0.6, 0.3)],
        nets=[
            Net("DGND", "Default", 4),
            Net("AGND", "Default", 4),
            Net("PGND", "Default", 4),
            Net("A_SIG", "Default", 3),
            Net("D_SIG", "Default", 2),
            Net("P_GATE", "Default", 2),
        ],
        zones=[
            {"uuid": "z-dgnd", "net": "DGND", "layers": ["In1.Cu"], "outline": [dgnd_ring]},
            {"uuid": "z-agnd", "net": "AGND", "layers": ["In1.Cu"], "outline": [agnd_ring]},
            {"uuid": "z-pgnd", "net": "PGND", "layers": ["In1.Cu"], "outline": [pgnd_ring]},
        ],
        footprints=[
            # Fixed anchors in each domain
            _fp("J_D", 4.0, 10.0, [("1", "D_SIG", 0.0, -1.0), ("2", "DGND", 0.0, 1.0)], locked=True),
            _fp("J_P", 76.0, 30.0, [("1", "P_GATE", 0.0, -1.0), ("2", "PGND", 0.0, 1.0)], locked=True),
            # Movable analog IC + analog signal-only feedback resistor (NO direct AGND pin!)
            _fp(
                "U_ANA", 65.0, 10.0,  # deliberately starts misplaced in PGND!
                [("1", "AGND", -1.5, -1.0), ("2", "A_SIG", 1.5, -1.0), ("3", "D_SIG", -1.5, 1.0), ("4", "AGND", 1.5, 1.0)],
                half=2.2,
            ),
            _fp(
                "R_ANA", 65.0, 20.0,  # pure signal passive connected only to U_ANA & C_ANA -> inferred AGND!
                [("1", "A_SIG", -0.6, 0.0), ("2", "A_SIG", 0.6, 0.0)],
                half=1.0,
            ),
            _fp(
                "C_ANA", 10.0, 45.0,  # starts misplaced in DGND!
                [("1", "A_SIG", -0.6, 0.0), ("2", "AGND", 0.6, 0.0)],
                half=1.0,
            ),
            # Movable digital IC starting misplaced inside AGND pocket
            _fp(
                "U_DIG", 34.0, 40.0,
                [("1", "D_SIG", -1.5, 0.0), ("2", "DGND", 1.5, 0.0)],
                half=2.0,
            ),
            # Movable power MOSFET starting misplaced inside DGND
            _fp(
                "Q_PWR", 10.0, 30.0,
                [("1", "P_GATE", -1.5, 0.0), ("2", "PGND", 1.5, 0.0)],
                half=2.0,
            ),
            # Multi-ground NetTie bridging AGND & DGND
            _fp(
                "NT1", 60.0, 50.0,
                [("1", "AGND", -1.0, 0.0), ("2", "DGND", 1.0, 0.0)],
                lib_id="NetTie:NetTie-2_SMD_Pad2.0mm",
                value="AGND-DGND",
                half=1.5,
            ),
        ],
    )
    board.reindex()
    return board


def test_split_ground_plane_detection_and_cold_start_retention() -> None:
    board = _split_ground_board()
    zones = domains.split_ground_plane_zones(board)
    assert set(zones) == {"AGND", "DGND", "PGND"}

    direct, inferred, bridges = domains.classify_split_ground_parts(board, zones)
    assert direct["U_ANA"] == "AGND"
    assert direct["C_ANA"] == "AGND"
    assert direct["U_DIG"] == "DGND"
    assert direct["Q_PWR"] == "PGND"
    assert inferred["R_ANA"] == "AGND"
    assert bridges["NT1"] == {"AGND", "DGND"}

    pb = problem.build(board, side_policy="top_only")
    assert pb.domain_terms, "split ground planes must emit domain_terms into PlaceProblem"

    # Run S1..S5 cold-start and confirm every single-domain part lands inside its exact non-convex ground plane!
    placed, _info = pipeline._solve_one(
        board, side_policy="top_only", mode="analytical", seed=42, budget_divisor=4,
    )
    agnd_poly = Polygon(board.zones[1]["outline"][0]).buffer(0.25)
    dgnd_poly = Polygon(board.zones[0]["outline"][0]).buffer(0.25)
    pgnd_poly = Polygon(board.zones[2]["outline"][0]).buffer(0.25)

    assert agnd_poly.covers(Point(placed.fp("U_ANA").x, placed.fp("U_ANA").y))
    assert agnd_poly.covers(Point(placed.fp("C_ANA").x, placed.fp("C_ANA").y))
    assert agnd_poly.covers(Point(placed.fp("R_ANA").x, placed.fp("R_ANA").y))
    assert dgnd_poly.covers(Point(placed.fp("U_DIG").x, placed.fp("U_DIG").y))
    assert pgnd_poly.covers(Point(placed.fp("Q_PWR").x, placed.fp("Q_PWR").y))

    # And NetTie NT1's AGND pad stays near/in AGND while its DGND pad stays near/in DGND!
    nt1 = placed.fp("NT1")
    nt1_pads = {p.net: pt for p, pt in nt1.pads_world()}
    assert agnd_poly.distance(Point(nt1_pads["AGND"])) < 1.5
    assert dgnd_poly.distance(Point(nt1_pads["DGND"])) < 1.5


def test_single_ground_plane_does_not_trigger_split_domains() -> None:
    board = _split_ground_board()
    board.zones = [
        {"uuid": "z-gnd", "net": "GND", "layers": ["In1.Cu"], "outline": [_rect(0.0, 0.0, 80.0, 60.0)]},
    ]
    assert domains.split_ground_plane_zones(board) == {}
    pb = problem.build(board, side_policy="top_only")
    assert pb.domain_terms == []
