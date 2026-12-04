# SPDX-License-Identifier: MIT
"""Unit tests for Wave 1 G5 diagnose.py 3-stage conflict-free critique_pipeline (Law P1)."""

from __future__ import annotations

from types import SimpleNamespace

from eda_agent.placer import diagnose

_FORBIDDEN_COORD_KEYS = frozenset({"x", "y", "x_mm", "y_mm", "pos", "pos_mm", "bbox", "bbox_mm", "location_mm"})


def _assert_no_raw_coords(obj: object, path: str = "root") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert k not in _FORBIDDEN_COORD_KEYS, f"Law P1 violation: raw coordinate key {k!r} at {path}"
            _assert_no_raw_coords(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_raw_coords(item, f"{path}[{idx}]")


def test_critique_pipeline_resolves_three_way_conflict_on_same_part() -> None:
    footprints = {
        "C7": SimpleNamespace(ref="C7", rotation=90.0),
        "C8": SimpleNamespace(ref="C8", rotation=0.0),
        "R4": SimpleNamespace(ref="R4", rotation=0.0),
        "U1": SimpleNamespace(ref="U1", rotation=0.0),
    }
    # C7 simultaneously triggers all 3 issues; C8 triggers via_gap_failed; R4 blocks U1's front.
    findings = [
        {
            "kind": "ic_front_blocked",
            "ic": "U1",
            "pin": "12",
            "net": "SPI_MOSI",
            "blockers": ["C7"],
            "refs": ["U1", "C7"],
        },
        {
            "kind": "ic_front_blocked",
            "ic": "U1",
            "pin": "14",
            "net": "SPI_SCK",
            "blockers": ["R4"],
            "refs": ["U1", "R4"],
        },
        {
            "kind": "via_gap_failed",
            "ref": "C7",
            "blocked_by": ["U1"],
            "refs": ["C7", "U1"],
        },
        {
            "kind": "via_gap_failed",
            "ref": "C8",
            "blocked_by": ["R4"],
            "refs": ["C8", "R4"],
        },
        {
            "kind": "pad_polarity_backwards",
            "ref": "C7",
            "target_ic": "U1",
            "net": "+3V3",
            "recommended_rotation_deg": 270,
            "refs": ["C7", "U1"],
        },
    ]

    pipe = diagnose.build_critique_pipeline(findings, footprints)
    _assert_no_raw_coords(pipe)

    # Strict stage ordering: Stage 1 (C7 rotate 270) -> Stage 2 (C8 nudge) -> Stage 3 (R4 push)
    assert pipe["total_actions"] == 3
    ordered = pipe["ordered_actions"]
    assert [(a["stage"], a["stage_name"], a["change"]["ref"]) for a in ordered] == [
        (1, "zero_displacement", "C7"),
        (2, "micro_nudge", "C8"),
        (3, "corridor_clear", "R4"),
    ]
    assert ordered[0]["tool"] == "placer__refine"
    assert ordered[0]["change"]["rotation_deg"] == 270
    assert ordered[1]["change"]["away_from_ref"] == "R4"
    assert ordered[1]["change"]["step_mm"] == 0.6
    assert ordered[2]["change"]["away_from_ref"] == "U1"
    assert ordered[2]["change"]["step_mm"] == 0.9

    # C7's Stage 2 and Stage 3 directives are cleanly deferred to Stage 1
    deferred = pipe["deferred_conflicts"]
    assert len(deferred) == 2
    assert {(d["ref"], d["kind"], d["owner_stage"]) for d in deferred} == {
        ("C7", "via_gap_failed", "zero_displacement"),
        ("C7", "ic_front_blocked", "zero_displacement"),
    }


def test_suggest_action_emits_symbolic_zero_coord_directives() -> None:
    a_pol = diagnose._suggest_action({
        "kind": "pad_polarity_backwards",
        "ref": "C3",
        "recommended_rotation_deg": 180,
    })
    assert a_pol == {"tool": "placer__refine", "change": {"ref": "C3", "rotation_deg": 180, "confidence": 0.90}}
    _assert_no_raw_coords(a_pol)

    a_vg = diagnose._suggest_action({
        "kind": "via_gap_failed",
        "ref": "C4",
        "blocked_by": ["U2"],
    })
    assert a_vg == {
        "tool": "placer__refine",
        "change": {"ref": "C4", "away_from_ref": "U2", "step_mm": 0.6, "confidence": 0.80},
    }
    _assert_no_raw_coords(a_vg)

    a_fr = diagnose._suggest_action({
        "kind": "ic_front_blocked",
        "ic": "U2",
        "blockers": ["R9"],
    })
    assert a_fr == {
        "tool": "placer__refine",
        "change": {"ref": "R9", "away_from_ref": "U2", "step_mm": 0.9, "confidence": 0.78},
    }
    _assert_no_raw_coords(a_fr)
