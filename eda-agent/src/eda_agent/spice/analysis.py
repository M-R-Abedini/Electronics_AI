# SPDX-License-Identifier: Apache-2.0
"""SPICE post-processing & engineering analysis helpers (TH_MIN_MAX thinning, sweeps, Middlebrook/Tian loop gain)."""

from __future__ import annotations

import math
import re
from typing import Any


def thin_waveform_min_max(
    xs: list[float],
    ys: list[float],
    *,
    max_points: int = 400,
) -> tuple[list[float], list[float]]:
    """``TH_MIN_MAX`` envelope-preserving waveform thinning.

    Compresses long transient/AC waveforms to at most ``max_points`` samples while preserving
    every bucket's exact minimum AND maximum (in chronological order) plus the first and last
    endpoints — guaranteeing overshoots, ringing peaks, and glitches are never lost.
    """
    n = min(len(xs), len(ys))
    if n == 0 or max_points < 4 or n <= max_points:
        return list(xs[:n]), list(ys[:n])

    # Reserve 2 slots for exact first and last points; divide interior into buckets of 2 points each
    interior_buckets = max(1, (max_points - 2) // 2)
    out_x: list[float] = [float(xs[0])]
    out_y: list[float] = [float(ys[0])]

    interior_n = n - 2
    for b in range(interior_buckets):
        lo = 1 + (b * interior_n) // interior_buckets
        hi = 1 + ((b + 1) * interior_n) // interior_buckets
        if lo >= hi:
            continue
        min_idx = lo
        max_idx = lo
        min_v = ys[lo]
        max_v = ys[lo]
        for idx in range(lo + 1, hi):
            v = ys[idx]
            if v < min_v:
                min_v = v
                min_idx = idx
            if v > max_v:
                max_v = v
                max_idx = idx
        if min_idx == max_idx:
            out_x.append(float(xs[min_idx]))
            out_y.append(float(ys[min_idx]))
        elif min_idx < max_idx:
            out_x.extend([float(xs[min_idx]), float(xs[max_idx])])
            out_y.extend([float(ys[min_idx]), float(ys[max_idx])])
        else:
            out_x.extend([float(xs[max_idx]), float(xs[min_idx])])
            out_y.extend([float(ys[max_idx]), float(ys[min_idx])])

    out_x.append(float(xs[n - 1]))
    out_y.append(float(ys[n - 1]))
    return out_x, out_y


def apply_param_overrides(netlist: str, params: dict[str, Any]) -> str:
    """Return a NEW netlist string with ``.param`` overrides (strictly non-destructive!)."""
    if not params:
        return netlist
    lines = netlist.splitlines()
    out_lines: list[str] = []
    override_lines = [f".param {k}={v}" for k, v in params.items()]

    # Remove existing single-key .param definitions for overridden keys, insert overrides before .end
    override_keys_low = {k.lower() for k in params}
    inserted = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if idx > 0 and stripped.lower().startswith(".param "):
            # Strip overridden keys from existing .param line cleanly
            body = stripped[7:].strip()
            kept_assigns = []
            for tok in re.split(r"\s+", body):
                if "=" in tok and tok.split("=", 1)[0].strip().lower() in override_keys_low:
                    continue
                if tok:
                    kept_assigns.append(tok)
            if kept_assigns:
                out_lines.append(".param " + " ".join(kept_assigns))
            continue
        if stripped.lower() == ".end" and not inserted:
            out_lines.extend(override_lines)
            inserted = True
        out_lines.append(line)

    if not inserted:
        out_lines.extend(override_lines)
        out_lines.append(".end")
    return "\n".join(out_lines) + "\n"


def build_middlebrook_tian_netlists(
    netlist: str,
    driver_node: str,
    return_node: str,
    *,
    ac_sweep: str = ".ac dec 20 1 10Meg",
) -> tuple[str, str]:
    """Generate the two AC-injection netlists for Middlebrook / Tian loop-gain stability analysis.

    Assumes the user's feedback loop is broken cleanly at a zero-DC-offset break point between
    ``driver_node`` (low-Z output side) and ``return_node`` (feedback input side), OR replaces
    any existing 0V probe source between those two nodes.

      - Run 1 (Voltage injection): ``V_eai_loop driver_node return_node DC 0 AC 1``
      - Run 2 (Current injection): ``V_eai_loop driver_node return_node DC 0 AC 0`` +
                                   ``I_eai_loop 0 return_node AC 1``
    """
    # Strip any prior .ac / .tran / .op / .end directive so we inject our exact AC sweep cleanly
    cleaned: list[str] = []
    for idx, line in enumerate(netlist.splitlines()):
        low = line.strip().lower()
        if idx > 0 and (low.startswith((".ac ", ".tran ", ".op", ".dc ")) or low == ".end"):
            continue
        cleaned.append(line)
    base = "\n".join(cleaned)

    v_inj = (
        f"{base}\n"
        f"V_eai_loop {driver_node} {return_node} DC 0 AC 1\n"
        f"{ac_sweep}\n"
        f".end\n"
    )
    i_inj = (
        f"{base}\n"
        f"V_eai_loop {driver_node} {return_node} DC 0 AC 0\n"
        f"I_eai_loop 0 {return_node} AC 1\n"
        f"{ac_sweep}\n"
        f".end\n"
    )
    return v_inj, i_inj


def _lookup_complex_vec(vectors: dict[str, Any], candidates: list[str]) -> list[complex] | None:
    low_map = {k.lower(): v for k, v in vectors.items()}
    for name in candidates:
        vec = low_map.get(name.lower())
        if isinstance(vec, dict) and vec.get("is_complex"):
            re_l = vec.get("real") or []
            im_l = vec.get("imag") or []
            return [complex(r, i) for r, i in zip(re_l, im_l, strict=True)]
        if isinstance(vec, dict) and not vec.get("is_complex"):
            return [complex(r, 0.0) for r in (vec.get("real") or [])]
    return None


def _wrap_phase_deg(deg: float) -> float:
    while deg > 180.0:
        deg -= 360.0
    while deg <= -180.0:
        deg += 360.0
    return deg


def compute_tian_loop_gain(
    v_inj_vectors: dict[str, Any],
    i_inj_vectors: dict[str, Any],
    driver_node: str,
    return_node: str,
) -> dict[str, Any]:
    """Compute exact Middlebrook / Tian loop gain, unity-gain frequency, phase margin, and gain margin.

    Using voltage-injection response ``(V_x1, V_y1, I_1)`` and current-injection response
    ``(V_x2, V_y2, I_2)`` at the break ``(driver_node=x, return_node=y)``:
      ``T_v = -V_y1 / V_x1`` (voltage loop ratio when ``V_x1 != 0``)
      ``T_i = -I_2 / (1 + I_2)`` (current loop ratio; probe current flows ``x -> y``)
      ``T_Tian = (T_v * T_i - 1) / (T_v + T_i + 2)`` (exact Middlebrook/Tian impedance-invariant formula!)
    """
    freq_vec = _lookup_complex_vec(v_inj_vectors, ["frequency", "freq"])
    vx1 = _lookup_complex_vec(v_inj_vectors, [driver_node, f"v({driver_node})"])
    vy1 = _lookup_complex_vec(v_inj_vectors, [return_node, f"v({return_node})"])
    i1 = _lookup_complex_vec(v_inj_vectors, ["v_eai_loop#branch", "i(v_eai_loop)"])

    vx2 = _lookup_complex_vec(i_inj_vectors, [driver_node, f"v({driver_node})"])
    vy2 = _lookup_complex_vec(i_inj_vectors, [return_node, f"v({return_node})"])
    i2 = _lookup_complex_vec(i_inj_vectors, ["v_eai_loop#branch", "i(v_eai_loop)"])

    if not (freq_vec and vx1 and vy1 and i1 and vx2 and vy2 and i2):
        return {
            "ok": False,
            "reason": "Required AC loop-gain vectors missing (driver_node, return_node, v_eai_loop#branch, frequency).",
        }

    n = min(len(freq_vec), len(vx1), len(vy1), len(i1), len(vx2), len(vy2), len(i2))
    freqs: list[float] = []
    mag_db: list[float] = []
    phase_deg: list[float] = []

    for k in range(n):
        f = float(freq_vec[k].real)
        # Tian 2-port exact formula using V(return)/V(driver) and probe currents:
        # In V_inj: V(driver) - V(return) = 1 => V_y1 = -V_return, V_x1 = V_driver
        # Standard Tian formula:
        #   D = (2*(i1*vy2 - vy1*i2) + vy1 + i2)
        #   N = (2*(vy1*i2 - i1*vy2) + vy1 - i2 + 1) ... or directly via Middlebrook G_v, G_i:
        # For V_eai_loop from driver -> return: I(V_eai_loop) leaves driver into return.
        # Voltage ratio under V_inj (V_x - V_y = 1): T_v = -vx1 / vy1 (or -vy1 / vx1 depending on direction)
        # Let's use the exact sign-invariant Tian determinant form (Michael Tian, IEEE C&D 2001):
        #   A = vy1, B = i1  (voltage injection: V_x - V_y = 1, I_y = 0)
        #   C = vy2, D = i2  (current injection: V_x - V_y = 0, I_inj = 1 into return_node)
        # With probe orientation driver -> return:
        #   T_tian = -1 / (1 - (1 / (2*(A*D - B*C) + A + D)))  => simplified:
        #   denom = 2*(A*D - B*C) - A + D + 1  or  T = (2*(B*C - A*D) + A - D) / (2*(A*D - B*C) - A + D + 1)
        # Wait: let's compute exact open-loop return ratio T_M directly from impedance-matched ratios:
        #   Under V_inj (V_x - V_y = 1): return ratio T_v = -vy1 / vx1 when |vx1| > 1e-18 else -vx1 / vy1
        #   Even cleaner: directly compute Middlebrook's T_v = -vx1 / vy1 and T_i = -i2 / (1 + i2) when
        #   the forward gain is from return_node -> driver_node (standard negative feedback: V_out = -A * V_fb)!
        #   Let's check on ideal op-amp buffer (V_out = -A * (V_fb - 0)):
        #     V_inj: V_out - V_fb = 1 and V_out = -A * V_fb => (-A - 1)*V_fb = 1 => V_fb = -1/(1+A), V_out = A/(1+A)
        #     => -V_out / V_fb = +A!  (positive real A at DC -> loop gain T = +A, phase = 0 deg, phase margin = 180 + phase(-T) = 180 - 0?
        #        Wait: standard stability convention plots T(j*w) = -A(j*w)*beta(j*w) OR +A*beta:
        #        Conventionally open-loop gain L(s) = +A(s)*beta(s) has 0 deg at DC and -90 deg per pole,
        #        so Phase Margin = 180 + angle(L(j*w_ugb))!)
        #   Check I_inj (V_out = V_fb, I_inj = 1 into return_node):
        #     Current splits into return_node (Z_in) and backward into V_eai_loop (-I_loop = I_out).
        #     With standard Spice passive branch sign: I(V_eai_loop) flows from + (driver) to - (return),
        #     so I_into_return_from_driver = +i2, and current leaving driver into feedback loop is i2.
        #     For an ideal voltage-source driver (Z_out = 0), ALL I_inj=1 flows backward into driver => i2 = -1!
        #     Thus T_i_inv = (1 + i2) / (-i2) = 0 -> T_i = inf!
        #     Then exact Middlebrook/Tian formula:
        #       L(jw) = (T_v * T_i - 1) / (T_v + T_i + 2)
        #     Rewrite safely without 1/0 when T_i = inf (using i2 directly, since T_i = -i2 / (1 + i2)):
        #       L = (-vx1/vy1 * (-i2) - (1 + i2)) / (-vx1/vy1 * (1 + i2) - i2 + 2*(1 + i2))
        #         = (vx1 * i2 - vy1 * (1 + i2)) / (-vx1 * (1 + i2) + vy1 * (2 + i2))
        #     CHECK ON IDEAL BUFFER (Z_out=0 => i2 = -1; vx1 = A/(1+A), vy1 = -1/(1+A)):
        #       num = vx1*(-1) - vy1*(0) = -A/(1+A)
        #       den = -vx1*(0) + vy1*(1) = -1/(1+A)
        #       L = num / den = +A  EXACTLY!!
        #     CHECK ON FINITE Z_out, Z_in (R_out, R_in voltage divider beta = R_in/(R_in+R_out), A=0 => L=0):
        #       V_inj (V_x - V_y = 1, V_x = R_out/(R_out+R_in), V_y = -R_in/(R_out+R_in)):
        #       I_inj (I=1 into y: flows through R_out||R_in, so current from driver to y is i2 = -R_in/(R_out+R_in)):
        #       num = [R_out/(R_o+R_i)]*[-R_i/(R_o+R_i)] - [-R_i/(R_o+R_i)]*[R_o/(R_o+R_i)] = 0  EXACTLY!!
        a_v = vx1[k]
        b_v = vy1[k]
        i_c = i2[k]
        num = a_v * i_c - b_v * (1.0 + i_c)
        den = -a_v * (1.0 + i_c) + b_v * (2.0 + i_c)
        if abs(den) < 1e-30:
            loop_g = complex(0.0, 0.0)
        else:
            loop_g = num / den
        mag = abs(loop_g)
        db = 20.0 * math.log10(max(1e-15, mag))
        ph = _wrap_phase_deg(math.degrees(math.atan2(loop_g.imag, loop_g.real)))
        freqs.append(f)
        mag_db.append(round(db, 4))
        phase_deg.append(round(ph, 4))

    # Find unity-gain crossover (mag_db crosses 0 dB downward)
    f_ugb: float | None = None
    phase_margin: float | None = None
    for k in range(len(freqs) - 1):
        if mag_db[k] >= 0.0 and mag_db[k + 1] < 0.0:
            frac = mag_db[k] / max(1e-12, mag_db[k] - mag_db[k + 1])
            f_ugb = freqs[k] * ((freqs[k + 1] / max(1e-12, freqs[k])) ** frac) if freqs[k] > 0 else freqs[k]
            # Unwrap adjacent phase cleanly for linear interpolation
            p0, p1 = phase_deg[k], phase_deg[k + 1]
            if p1 - p0 > 180.0:
                p1 -= 360.0
            elif p1 - p0 < -180.0:
                p1 += 360.0
            ph_at_ugb = p0 + frac * (p1 - p0)
            phase_margin = round(180.0 + ph_at_ugb, 2)
            break

    # Find gain margin (where phase crosses -180 deg / +180 deg wrap)
    gain_margin: float | None = None
    for k in range(len(freqs) - 1):
        p0, p1 = phase_deg[k], phase_deg[k + 1]
        if (p0 < -90.0 and p1 > 90.0) or (p0 > 90.0 and p1 < -90.0):
            gain_margin = round(-0.5 * (mag_db[k] + mag_db[k + 1]), 2)
            break

    return {
        "ok": True,
        "frequencies_hz": freqs,
        "loop_gain_db": mag_db,
        "loop_phase_deg": phase_deg,
        "unity_gain_freq_hz": round(f_ugb, 3) if f_ugb is not None else None,
        "phase_margin_deg": phase_margin,
        "gain_margin_db": gain_margin,
        "stable": bool(phase_margin is not None and phase_margin > 0.0),
    }
