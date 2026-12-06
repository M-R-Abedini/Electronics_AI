# SPDX-License-Identifier: MIT
"""Unit tests for RouterConfig.deterministic and repair pass-cap behavior."""

from __future__ import annotations

from dataclasses import replace

from eda_agent.placer.route.freerouting import RouterConfig


def test_router_config_deterministic_flag_does_not_change_cli_flags():
    base = RouterConfig(neck_width_um=150.0, max_passes=5, timeout_s=1800, deterministic=False)
    det = replace(base, deterministic=True)
    assert base.flags() == det.flags()
    assert det.deterministic is True
    assert base.deterministic is False
