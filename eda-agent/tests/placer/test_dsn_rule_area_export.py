"""Rule areas that allow tracks and vias must not become Specctra (keepout ...) shapes.

KiCad's DSN exporter writes every rule area as a full keepout. A placement region (a
floorplan area used by mechanical "region" claims) or an area named only by a custom DRC rule
restricts no copper; exported as a keepout it walls off every pad inside it from the router.
"""
from __future__ import annotations

import json
import re

import pytest
from eda_agent.placer import corpus
from eda_agent.placer.io.kicad import run_helper

_STICKHUB_PATH = corpus.get("stickhub").path
pytestmark = pytest.mark.skipif(
    not _STICKHUB_PATH.is_file(),
    reason="StickHub corpus board unavailable (KiCad 10 demos not installed; "
    "set ELECTRONICS_AI_KICAD to the KiCad install root)",
)


def _rule_area(name: str, uuid: str, rect: tuple[float, float, float, float], copper: str) -> str:
    x0, y0, x1, y1 = rect
    return f"""
	(zone
		(layers "F.Cu" "B.Cu")
		(uuid "{uuid}")
		(name "{name}")
		(hatch edge 0.5)
		(connect_pads
			(clearance 0)
		)
		(min_thickness 0.25)
		(keepout
			(tracks {copper})
			(vias {copper})
			(pads allowed)
			(copperpour allowed)
			(footprints allowed)
		)
		(placement
			(enabled no)
			(sheetname "")
		)
		(fill
			(thermal_gap 0.5)
			(thermal_bridge_width 0.5)
			(island_removal_mode 0)
		)
		(polygon
			(pts
				(xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1})
			)
		)
	)"""


def test_placement_only_rule_areas_are_not_dsn_keepouts(tmp_path):
    text = _STICKHUB_PATH.read_text(encoding="utf-8")
    areas = (_rule_area("REGION_ONLY", "11111111-2222-4333-8444-555555555555", (101.0, 61.0, 109.0, 69.0), "allowed")
             + _rule_area("REAL_KEEPOUT", "66666666-7777-4888-8999-aaaaaaaaaaaa", (201.0, 61.0, 209.0, 69.0),
                          "not_allowed"))
    end = text.rstrip().rfind(")")
    src = tmp_path / "stickhub.kicad_pcb"
    src.write_text(text[:end] + areas + "\n)\n", encoding="utf-8")
    keep = tmp_path / "keep.json"
    keep.write_text("{}", encoding="utf-8")
    out_json = tmp_path / "prepare.json"
    run_helper("prepare", src, keep, tmp_path / "prepared.kicad_pcb", tmp_path / "board.dsn", out_json)

    dsn = (tmp_path / "board.dsn").read_text(encoding="utf-8")
    keepouts = re.findall(r"\(keepout [^\n]*\(polygon \S+ 0 ([^)]*)\)", dsn)

    def has_rect(x0: float, x1: float) -> bool:
        return any({f"{x0 * 1000:g}", f"{x1 * 1000:g}"} <= set(k.split()) for k in keepouts)

    assert not has_rect(101.0, 109.0), "placement-only rule area was exported as a keepout"
    assert has_rect(201.0, 209.0), "a real track/via keepout must still reach the router"
    assert json.loads(out_json.read_text(encoding="utf-8"))["rule_areas_not_exported"] >= 1
    assert "REGION_ONLY" in (tmp_path / "prepared.kicad_pcb").read_text(encoding="utf-8")
