# SPDX-License-Identifier: Apache-2.0
"""Phase 4.4 Gate: Isolated ngspice.dll subprocess SPICE engine, Windows Job Object, Middlebrook/Tian, TH_MIN_MAX & crash fuzzing."""

from __future__ import annotations

import math
import sys

import pytest
from eda_agent.spice import (
    apply_param_overrides,
    find_ngspice_dll,
    run_loop_gain_isolated,
    run_param_sweep_isolated,
    run_spice_isolated,
    thin_waveform_min_max,
)

HAS_NGSPICE_DLL = find_ngspice_dll() is not None


def test_th_min_max_waveform_thinning_preserves_sharp_glitch_and_endpoints():
    # 2000-sample sine wave with one sharp overshoot spike at index 777 and dip at index 1333
    xs = [i * 1e-6 for i in range(2000)]
    ys = [math.sin(2.0 * math.pi * i / 400.0) for i in range(2000)]
    ys[777] = 9.75   # sharp positive spike
    ys[1333] = -8.50  # sharp negative undershoot

    tx, ty = thin_waveform_min_max(xs, ys, max_points=100)
    assert len(tx) <= 100 and len(tx) == len(ty)
    assert tx[0] == xs[0] and tx[-1] == xs[-1]
    assert max(ty) == pytest.approx(9.75)   # Exact spike preserved!
    assert min(ty) == pytest.approx(-8.50)  # Exact undershoot preserved!
    assert tx == sorted(tx)  # Chronological order preserved!


def test_non_destructive_param_override_does_not_mutate_source():
    orig = "RC Sweep\n.param RVAL=1k\nV1 in 0 DC 5\nR1 in out {RVAL}\nR2 out 0 1k\n.op\n.end\n"
    mod = apply_param_overrides(orig, {"RVAL": "4k"})
    assert ".param RVAL=1k" in orig  # Original string strictly untouched
    assert ".param RVAL=4k" in mod and ".param RVAL=1k" not in mod


@pytest.mark.skipif(not HAS_NGSPICE_DLL, reason="KiCad ngspice.dll not installed")
def test_isolated_rc_ac_and_transient_th_min_max_and_job_object():
    # 1. Exact RC low-pass AC verification: fc = 1 / (2*pi*1k*1uF) = 159.155 Hz (-3.01 dB, -45 deg)
    ac_net = """\
RC Low-Pass AC Verification
V1 in 0 AC 1
R1 in out 1k
C1 out 0 1u
.ac dec 30 10 100k
.end
"""
    res = run_spice_isolated(ac_net, max_points=0)
    assert res.ok is True, f"AC sim failed: {res}"
    assert res.plot.startswith("ac")
    if sys.platform == "win32":
        assert res.job_object_active is True  # Windows Job Object OOM cap active!

    freqs = res.vectors["frequency"]["real"]
    out_re = res.vectors["out"]["real"]
    out_im = res.vectors["out"]["imag"]
    idx_fc = min(range(len(freqs)), key=lambda i: abs(freqs[i] - 159.155))
    mag_db = 20.0 * math.log10(math.hypot(out_re[idx_fc], out_im[idx_fc]))
    phase_deg = math.degrees(math.atan2(out_im[idx_fc], out_re[idx_fc]))
    assert mag_db == pytest.approx(-3.01, abs=0.35)
    assert phase_deg == pytest.approx(-45.0, abs=2.5)

    # 2. Long transient (>2000 pts) thinned cleanly with TH_MIN_MAX to <= 120 pts
    tran_net = """\
RC Step Transient
V1 in 0 PULSE(0 5 0 1u 1u 5m 10m)
R1 in out 1k
C1 out 0 1u
.tran 2u 5m
.end
"""
    tres = run_spice_isolated(tran_net, max_points=120)
    assert tres.ok is True, f"Transient sim failed: {tres}"
    out_vec = tres.vectors["out"]
    assert out_vec.get("thinned") is True
    assert out_vec["length"] <= 120
    assert out_vec["original_length"] > 1000
    assert max(out_vec["real"]) == pytest.approx(5.0, abs=0.1)


@pytest.mark.skipif(not HAS_NGSPICE_DLL, reason="KiCad ngspice.dll not installed")
def test_non_destructive_param_sweep_and_middlebrook_tian_loop_gain():
    # 1. Non-destructive DC divider sweep: Vout = 10V * 1k / (RVAL + 1k)
    sweep_net = """\
Divider Sweep
.param RVAL=1k
V1 in 0 DC 10
R1 in out {RVAL}
R2 out 0 1k
.op
.end
"""
    sw = run_param_sweep_isolated(sweep_net, "RVAL", ["1k", "3k", "9k"])
    assert sw["ok"] is True and sw["step_count"] == 3
    vouts = [step["vectors"]["out"]["real"][0] for step in sw["steps"]]
    assert vouts == pytest.approx([5.0, 2.5, 1.0], abs=1e-3)

    # 2. Middlebrook / Tian loop-gain analysis on a 2-pole compensated op-amp feedback loop:
    #    Open-loop DC gain A0 = 1000 (60 dB), dominant pole p1 = 1 kHz (R1=1k, C1=159.15n),
    #    second pole p2 = 2 MHz (R2=1k, C2=79.58p) => f_ugb ~ 1 MHz, Phase Margin ~ 63.4 deg!
    loop_net = """\
Two-Pole Compensated Op-Amp Loop (break between driver and fb)
* Error amp: V(p1_in) = -1000 * V(fb)
E_gain p1_in 0 0 fb 1000
* Dominant pole at 1 kHz: 1 / (2*pi*1k*159.15n) = 1000 Hz
R_p1 p1_in p1_out 1k
C_p1 p1_out 0 159.155n
* Buffer + second pole at 2 MHz: 1 / (2*pi*1k*79.58p) = 2.0 MHz
E_buf p2_in 0 p1_out 0 1
R_p2 p2_in driver 1k
C_p2 driver 0 79.577p
* Feedback load resistor at return node
R_fb fb 0 100k
.end
"""
    lg = run_loop_gain_isolated(loop_net, "driver", "fb", ac_sweep=".ac dec 25 10 20Meg")
    assert lg["ok"] is True, f"Tian loop-gain failed: {lg}"
    assert lg["stable"] is True
    # Analytical check: f_ugb ~ 0.9 MHz - 1.0 MHz, Phase Margin = 180 - 90 - atan(f_ugb/2MHz) ~ 63-66 deg!
    assert lg["unity_gain_freq_hz"] is not None
    assert 700_000.0 <= lg["unity_gain_freq_hz"] <= 1_150_000.0
    assert lg["phase_margin_deg"] is not None
    assert 55.0 <= lg["phase_margin_deg"] <= 72.0


@pytest.mark.skipif(not HAS_NGSPICE_DLL, reason="KiCad ngspice.dll not installed")
def test_fuzz_malformed_and_pathological_netlists_100pct_host_survival():
    """HARD KILL TRIGGER GATE: host process MUST survive 100% of malformed/singular/exit/timeout netlists!"""
    adversarial_netlists = [
        # 1. Completely empty / whitespace
        "",
        # 2. Pure garbage / binary-like syntax corruption
        "Title\n@@@ $$$ ### !!!\nX_BAD 1 2 3 NONEXISTENT_SUBCKT\n.tran 1n 1u\n.end\n",
        # 3. Direct voltage-source short (singular matrix!)
        "Shorted Sources\nV1 n1 0 DC 5\nV2 n1 0 DC 12\n.op\n.end\n",
        # 4. Floating unconnected capacitor / singular DC topology
        "Floating Node\nC1 a b 1u\n.op\n.end\n",
        # 5. Deeply nested unclosed parentheses & huge garbage tokens
        "Expr Bomb\nV1 in 0 DC 1\nB1 out 0 V=" + "(" * 80 + "v(in)" + "\n.op\n.end\n",
        # 6. Explicit ngspice quit command triggering ControlledExit!
        "Quit Bomb\nV1 in 0 DC 1\nR1 in 0 1k\n.control\nquit 7\n.endc\n.end\n",
        # 7. Zero-value resistor / NaN expression
        "Zero R\nV1 in 0 DC 5\nR1 in 0 0\n.op\n.end\n",
        # 8. Undefined model reference
        "Missing Model\nQ1 c b 0 MISSING_NPN_MODEL\nV1 c 0 DC 5\n.op\n.end\n",
    ]

    for idx, bad_net in enumerate(adversarial_netlists):
        res = run_spice_isolated(bad_net, timeout_s=8.0, max_memory_mb=256)
        # Host survived! And every pathological case MUST return a structured non-raising result
        assert isinstance(res.ok, bool), f"Fuzz case #{idx} did not return structured result"
        if idx in (0, 1, 2, 4, 5, 7):
            assert res.ok is False, f"Fuzz case #{idx} unexpectedly succeeded: {res}"

    # Verify host can STILL run a clean simulation immediately after all adversarial fuzz cases!
    clean = "Post-Fuzz Sanity\nV1 in 0 DC 3.3\nR1 in out 1k\nR2 out 0 1k\n.op\n.end\n"
    after = run_spice_isolated(clean)
    assert after.ok is True
    assert after.vectors["out"]["real"][0] == pytest.approx(1.65, abs=1e-3)
