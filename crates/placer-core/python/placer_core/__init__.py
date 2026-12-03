# SPDX-License-Identifier: MIT
"""Electronics AI placement core (Rust): geometry, incremental cost, legalization, annealing, grid A* (S6a)."""

from ._core import (
    PlacementProblem,
    TiledGridRouter,
    __version__,
    grid_astar,
    grid_escape_witness,
    hpwl,
    pathfinder_estimate,
)

__all__ = [
    "PlacementProblem",
    "TiledGridRouter",
    "__version__",
    "grid_astar",
    "grid_escape_witness",
    "hpwl",
    "pathfinder_estimate",
]
