"""keep_placement routing keeps locked pre-route copper (write_board keep_locked_routing)."""
from __future__ import annotations

import re

import pytest
from eda_agent.placer import corpus
from eda_agent.placer.io.kicad import read_board, write_board

_STICKHUB_PATH = corpus.get("stickhub").path
pytestmark = pytest.mark.skipif(
    not _STICKHUB_PATH.is_file(),
    reason="StickHub corpus board unavailable (KiCad 10 demos not installed; "
    "set ELECTRONICS_AI_KICAD to the KiCad install root)",
)


def _lock_first_segments(src_text: str, count: int) -> str:
    """Mark the first ``count`` track segments locked, as a designer's pre-route copper."""
    done = 0

    def lock(m: re.Match) -> str:
        nonlocal done
        if done >= count:
            return m.group(0)
        done += 1
        return m.group(0) + "\n\t\t(locked yes)"

    return re.sub(r"\(segment(?=\s)", lock, src_text)


def test_keep_locked_routing_keeps_only_locked_copper(tmp_path):
    src = tmp_path / "stickhub.kicad_pcb"
    src.write_text(_lock_first_segments(_STICKHUB_PATH.read_text(encoding="utf-8"), 3), encoding="utf-8")
    board = read_board(src)
    tracks_in = board.routing.get("tracks", ())
    locked_in = [t for t in tracks_in if t.get("locked")]
    assert len(locked_in) == 3 and len(tracks_in) > 3

    kept = read_board(write_board(src, board, tmp_path / "kept.kicad_pcb", strip_routing=True,
                                  unfill_zones=True, keep_locked_routing=True))
    tracks_kept = kept.routing.get("tracks", ())
    assert len(tracks_kept) == 3
    assert all(t.get("locked") for t in tracks_kept)
    assert not [v for v in kept.routing.get("vias", ()) if not v.get("locked")]

    stripped = read_board(write_board(src, board, tmp_path / "stripped.kicad_pcb", strip_routing=True,
                                      unfill_zones=True))
    assert not stripped.routing.get("tracks", ())


def test_macro_apply_strip_unlocked_and_s6a_preserve_locked_copper(tmp_path):
    """S6a's apply_instance(..., strip='unlocked') must keep designer pre-route locked copper."""
    from eda_agent.placer.macro import Instance, MTrack
    from eda_agent.placer.macro_proof import apply_instance
    from eda_agent.placer.route.s6a import _existing_locked_copper

    src = tmp_path / "stickhub.kicad_pcb"
    src.write_text(_lock_first_segments(_STICKHUB_PATH.read_text(encoding="utf-8"), 3), encoding="utf-8")
    board = read_board(src)
    locked_pre = _existing_locked_copper(board)
    assert len(locked_pre) == 3

    # Add 1 synthetic S6a locked track with strip="unlocked" -> all 3 pre-locked tracks + 1 new track survive.
    extra = MTrack(net=locked_pre[0]["net"], layer=locked_pre[0]["layer"], width=0.25,
                   points=((100.0, 60.0), (102.0, 60.0)))
    out = tmp_path / "s6a_kept.kicad_pcb"
    apply_instance(src, Instance({}, [extra], [], [], [], False), out, keep_only=None, strip="unlocked")
    after = read_board(out)
    tracks_after = after.routing.get("tracks", ())
    assert len(tracks_after) == 4
    assert all(t.get("locked") for t in tracks_after)
