# SPDX-License-Identifier: Apache-2.0
"""Deterministic fabrication release packager, ``gerber_compare``, and isolated Git snapshots."""

from .fab_release import FabReleaseResult, ReleaseWaiver, build_fab_release
from .gerber_compare import (
    GERBER_EXTS,
    GerberGeometry,
    compare_gerber_dirs,
    compare_gerber_files,
    parse_gerber_geometry,
    rasterize_gerber,
)
from .git_snapshot import (
    DeletionGateError,
    SnapshotResult,
    check_user_boundary_deletion_gate,
    count_pcb_footprints,
    count_sch_symbols,
    create_isolated_git_snapshot,
    list_eai_snapshots,
)

__all__ = [
    "GERBER_EXTS",
    "DeletionGateError",
    "FabReleaseResult",
    "GerberGeometry",
    "ReleaseWaiver",
    "SnapshotResult",
    "build_fab_release",
    "check_user_boundary_deletion_gate",
    "compare_gerber_dirs",
    "compare_gerber_files",
    "count_pcb_footprints",
    "count_sch_symbols",
    "create_isolated_git_snapshot",
    "list_eai_snapshots",
    "parse_gerber_geometry",
    "rasterize_gerber",
]
