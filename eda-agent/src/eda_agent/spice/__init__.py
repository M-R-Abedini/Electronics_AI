# SPDX-License-Identifier: Apache-2.0
"""Isolated ``ngspice.dll`` subprocess SPICE simulation & stability analysis engine."""

from .analysis import (
    apply_param_overrides,
    build_middlebrook_tian_netlists,
    compute_tian_loop_gain,
    thin_waveform_min_max,
)
from .runner import (
    SpiceRunResult,
    find_ngspice_dll,
    run_loop_gain_isolated,
    run_param_sweep_isolated,
    run_spice_isolated,
)

__all__ = [
    "SpiceRunResult",
    "apply_param_overrides",
    "build_middlebrook_tian_netlists",
    "compute_tian_loop_gain",
    "find_ngspice_dll",
    "run_loop_gain_isolated",
    "run_param_sweep_isolated",
    "run_spice_isolated",
    "thin_waveform_min_max",
]
