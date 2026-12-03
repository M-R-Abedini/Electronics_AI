# Phase 0 Unified Blind Head-to-Head Scoreboard (`Set U1` — 100% Unseen OSHW Boards)

- **Generated (UTC):** 2026-12-02T22:10:55+00:00
- **Zero Data Leakage:** None of these 6 boards exist in `corpus.py`, `Backplane/routebench.py`, or `kistack`. Holdout `Set U2` (`5` boards) remains SHA-256 sealed.
- **Apples-to-Apples Grading Authority:** Stock KiCad `10.0.8` DRC (`delta_drc` after zone refill), 20-rule EMC/SI/PI/HV lint (`eval/lint.py`), and `senior_scorecard.py` (`pro_score_v1` evaluated placement-only with RUDY on every row; `fixed` = S1 mechanical anchors).
- **Important Caveat on `glasgow_fpga`:** Original repo file is legacy KiCad `5.0.0-rc1` (`version 20171130`) containing a board-wide `(layers F&B.Cu)` keepout banning tracks+vias everywhere once saved by KiCad 10 `pcbnew`. The other **5 boards are native KiCad 8.0 / 9.0**.

## 1. Track A1 & A2 — Placement Precision (Human Expert vs Electronics_AI vs kistack-style Local Polish)

| Board (FPs/L) | Engine | Legal (New Hard) | Pro v1 (Place) | Signal HPWL (mm) | Crossings | Decap p50/p90 | Polarity Backwards | Via Gap >1.2mm | Blocked IC Fronts | Lint Raw | Notes |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `glasgow_fpga` (118/4L) | Human Expert | PASS (0) | 73.25 | 1662.48 | 263 | None/None | **22/46** | **0/58** | **36/165** | 59.18 | ref DRC=5 |
| `glasgow_fpga` (118/4L) | Electronics_AI (A1) | PASS (0) | 76.43 | 1504.47 | 184 | None/None | **17/39** | **4/58** | **28/165** | 66.96 | cov=38.5% |
| `glasgow_fpga` (118/4L) | EAI + kistack Local (A2) | kept | 76.05 | — | 186 | None/None | **17/39** | **4/58** | **28/165** | 66.96 | ic=U1, moves=3 |
| `ch32v305_uac2_dac` (98/2L) | Human Expert | PASS (0) | 73.52 | 599.73 | 48 | 3.512/7.526 | **6/32** | **1/43** | **4/66** | 89.13 | ref DRC=10 |
| `ch32v305_uac2_dac` (98/2L) | Electronics_AI (A1) | PASS (0) | 84.79 | 641.85 | 41 | 1.969/3.453 | **2/32** | **1/43** | **26/66** | 76.04 | cov=61.1% |
| `ch32v305_uac2_dac` (98/2L) | EAI + kistack Local (A2) | kept | 84.48 | — | 41 | 1.969/3.453 | **2/32** | **1/43** | **26/66** | 76.04 | ic=IC1, moves=1 |
| `adum3165_usb_isolator` (64/4L) | Human Expert | PASS (0) | 82.25 | 474.77 | 57 | 1.699/2.321 | **0/0** | **0/0** | **9/60** | 73.16 | ref DRC=5 |
| `adum3165_usb_isolator` (64/4L) | Electronics_AI (A1) | PASS (0) | 83.21 | 697.18 | 121 | 1.674/5.252 | **0/0** | **0/0** | **6/60** | None | review=needs_evidence |
| `adum3165_usb_isolator` (64/4L) | EAI + kistack Local (A2) | kept | 83.21 | — | 121 | 1.674/5.252 | **0/0** | **0/0** | **6/60** | None | ic=U6, moves=0 |
| `antmicro_usbc_pd` (124/4L) | Human Expert | FAIL (9) | 61.87 | 331.1 | 32 | 5.224/15.619 | **0/20** | **8/53** | **6/52** | 29.8 | ref DRC=4 |
| `antmicro_usbc_pd` (124/4L) | Electronics_AI (A1) | FAIL (1) | 57.52 | 970.26 | 328 | 4.714/19.074 | **2/9** | **6/53** | **12/52** | None | s4_failed=['U2'] |
| `antmicro_usbc_pd` (124/4L) | EAI + kistack Local (A2) | kept | 57.75 | — | 334 | 4.714/19.074 | **2/10** | **5/53** | **13/52** | None | ic=U2, moves=4 |
| `electroniccats_catsniffer` (100/4L) | Human Expert | FAIL (1) | 68.22 | 1109.21 | 188 | 2.97/4.948 | **5/43** | **0/48** | **6/150** | 64.39 | ref DRC=64 |
| `electroniccats_catsniffer` (100/4L) | Electronics_AI (A1) | PASS (0) | 82.72 | 1021.57 | 115 | 1.49/3.297 | **5/42** | **1/48** | **42/150** | 76.69 | cov=69.8% |
| `electroniccats_catsniffer` (100/4L) | EAI + kistack Local (A2) | kept | 82.08 | — | 116 | 1.49/3.297 | **2/42** | **1/48** | **35/150** | 76.69 | ic=U8, moves=5 |
| `cardio_ecg_frontend` (61/2L) | Human Expert | FAIL (13) | 73.29 | 393.02 | 56 | 3.507/4.518 | **5/14** | **0/17** | **2/28** | 93.67 | ref DRC=0 |
| `cardio_ecg_frontend` (61/2L) | Electronics_AI (A1) | PASS (0) | 90.68 | 312.58 | 27 | 1.409/2.356 | **3/14** | **0/17** | **12/28** | 99.84 | cov=61.0% |
| `cardio_ecg_frontend` (61/2L) | EAI + kistack Local (A2) | kept | 90.68 | — | 27 | 1.409/2.356 | **3/14** | **0/17** | **12/28** | 99.84 | ic=U1, moves=0 |

## 2. Track B1 — Partial Signal Routing (15 Stripped 2-Pin Signal Nets, Locked Expert Copper)

| Board | Nets | SketchRoute Cov | SketchRoute Vias | SketchRoute DRC | SketchRoute Time | EAI Cov | EAI Vias | EAI DRC | EAI Total Time |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `glasgow_fpga` | 15 | 93.3% | 4 | 162 | 0.61s | 40.0% | 158 | 158 | 62.83s |
| `ch32v305_uac2_dac` | 15 | 72.2% | 8 | 0 | 0.37s | 77.8% | 77 | 0 | 50.58s |
| `adum3165_usb_isolator` | 15 | 100.0% | 9 | 0 | 0.28s | 100.0% | 182 | 0 | 60.45s |
| `antmicro_usbc_pd` | 15 | 100.0% | 0 | 0 | 0.12s | 0.0% | 229 | 0 | 61.98s |
| `electroniccats_catsniffer` | 15 | 80.0% | 23 | 11 | 13.6s | 40.0% | 171 | 11 | 57.56s |
| `cardio_ecg_frontend` | 15 | 86.7% | 7 | 1 | 0.95s | 20.0% | 38 | 1 | 48.64s |

## 3. Track B2 — Full-Board Routing on Untouched Expert Placement (Electronics_AI vs Backplane SketchRoute)

| Board (FPs/L) | EAI Cov (Unr) | EAI Vias | EAI DRC | EAI Lint Raw | EAI Time (s) | Sketch Cov (Unr) | Sketch Vias | Sketch DRC | Sketch Lint Raw | Sketch Time (s) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `glasgow_fpga` (118/4L) | 53.8% (156) | 0 | 0 | **66.96** | 137.03 | **91.5% (26)** | 248 | 199 | **56.09** | 51.03 |
| `ch32v305_uac2_dac` (98/2L) | 75.0% (54) | 31 | 0 | **100.0** | 88.95 | **100.0% (0)** | 98 | 0 | **58.7** | 2.47 |
| `adum3165_usb_isolator` (64/4L) | 94.9% (9) | 62 | 0 | **51.35** | 131.12 | **100.0% (0)** | 76 | 0 | **13.16** | 1.33 |
| `antmicro_usbc_pd` (124/4L) | 45.8% (141) | 1 | 0 | **100.0** | 104.02 | **100.0% (0)** | 86 | 0 | **23.92** | 4.89 |
| `electroniccats_catsniffer` (100/4L) | 74.6% (63) | 53 | 0 | **62.42** | 92.83 | **91.7% (15)** | 172 | 0 | **56.9** | 60.03 |
| `cardio_ecg_frontend` (61/2L) | 64.8% (37) | 1 | 0 | **99.54** | 76.36 | **75.0% (20)** | 21 | 0 | **89.84** | 5.04 |

## 4. Phase 0 Helper Overhead Telemetry (Worker Decision Gate — Threshold >= 15%)

| Board | Track | Total (s) | Helper Overhead (s) | Freerouting (s) | Reroute (s) | DRC (s) | Helper Share % | Warranted? |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `glasgow_fpga` | A1 (EAI Placed+Routed) | 148.12 | 37.5 | 65.09 | 39.72 | 5.8 | **25.3%** | **True** |
| `glasgow_fpga` | B2 (Expert Placed+EAI Routed) | 137.03 | 26.29 | 64.53 | 40.72 | 5.48 | **19.2%** | **True** |
| `ch32v305_uac2_dac` | A1 (EAI Placed+Routed) | 82.19 | 11.02 | 66.52 | 0.0 | 4.64 | **13.4%** | **False** |
| `ch32v305_uac2_dac` | B2 (Expert Placed+EAI Routed) | 88.95 | 11.98 | 70.83 | 0.0 | 6.14 | **13.5%** | **False** |
| `adum3165_usb_isolator` | B2 (Expert Placed+EAI Routed) | 131.12 | 46.99 | 68.36 | 0.0 | 15.78 | **35.8%** | **True** |
| `antmicro_usbc_pd` | B2 (Expert Placed+EAI Routed) | 104.02 | 27.38 | 67.33 | 0.0 | 9.31 | **26.3%** | **True** |
| `electroniccats_catsniffer` | A1 (EAI Placed+Routed) | 144.51 | 39.12 | 64.95 | 35.36 | 5.09 | **27.1%** | **True** |
| `electroniccats_catsniffer` | B2 (Expert Placed+EAI Routed) | 92.83 | 24.19 | 63.62 | 0.0 | 5.01 | **26.1%** | **True** |
| `cardio_ecg_frontend` | A1 (EAI Placed+Routed) | 77.55 | 9.6 | 63.2 | 0.0 | 4.75 | **12.4%** | **False** |
| `cardio_ecg_frontend` | B2 (Expert Placed+EAI Routed) | 76.36 | 8.38 | 63.17 | 0.0 | 4.81 | **11.0%** | **False** |
