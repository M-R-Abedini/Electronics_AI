# Phase 0 Blind Head-to-Head Benchmark Report (`blind_u1` — 100% Unseen Boards)

- **Generated (UTC):** 2026-12-02T22:03:26+00:00
- **Zero Data Leakage:** None of these boards exist in `corpus.py`, `Backplane/routebench.py`, or `kistack`.
- **Grading Authority:** Stock KiCad `10.0.8` DRC (`delta_drc` vs pre-existing board DRC), 20-rule EMC/SI/PI/HV lint (`eval/lint.py`), and `senior_scorecard.py`.

## 1. Track A1 & A2 — Placement Precision (Human Expert vs Electronics_AI vs kistack-style Local Polish)

| Board | Domain | FPs / L | Engine | Legal | Pro v1 | HPWL (mm) | Crossings | Decap p50/p90 | Polarity Backwards | Via Gap Fail (>1.2mm) | Blocked IC Fronts | Lint Raw |
| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `glasgow_fpga` | fpga_usb2_level_shifters | 118/4L | Human Expert | True | 73.25 | 0.0 | 263 | None/None | **22/46** | **0/58** | **36/165** | 59.18 |
| `glasgow_fpga` | fpga_usb2_level_shifters | 118/4L | Electronics_AI (A1) | True | 48.74 | 0.0 | 184 | None/None | **17/39** | **4/58** | **28/165** | 66.96 |
| `glasgow_fpga` | fpga_usb2_level_shifters | 118/4L | EAI + kistack Local (A2) | True | 76.05 | 0.0 | 186 | None/None | **17/39** | **4/58** | **28/165** | 66.96 |
| `ch32v305_uac2_dac` | mixed_signal_audio_usb | 98/2L | Human Expert | False | 73.52 | 0.0 | 48 | 3.512/7.526 | **6/32** | **1/43** | **4/66** | 89.13 |
| `ch32v305_uac2_dac` | mixed_signal_audio_usb | 98/2L | Electronics_AI (A1) | False | 71.17 | 0.0 | 41 | 1.969/3.453 | **2/32** | **1/43** | **26/66** | 76.04 |
| `ch32v305_uac2_dac` | mixed_signal_audio_usb | 98/2L | EAI + kistack Local (A2) | False | 84.48 | 0.0 | 41 | 1.969/3.453 | **2/32** | **1/43** | **26/66** | 76.04 |
| `adum3165_usb_isolator` | hv_isolation_hs_usb_dcdc | 64/4L | Human Expert | False | 82.25 | 0.0 | 57 | 1.699/2.321 | **0/0** | **0/0** | **9/60** | 73.16 |
| `adum3165_usb_isolator` | hv_isolation_hs_usb_dcdc | 64/4L | Electronics_AI (A1) | False | 83.21 | 0.0 | 121 | 1.674/5.252 | **0/0** | **0/0** | **6/60** | None |
| `adum3165_usb_isolator` | hv_isolation_hs_usb_dcdc | 64/4L | EAI + kistack Local (A2) | False | 83.21 | 0.0 | 121 | 1.674/5.252 | **0/0** | **0/0** | **6/60** | None |
| `antmicro_usbc_pd` | power_smps_usbc_pd | 124/4L | Human Expert | False | 61.87 | 0.0 | 32 | 5.224/15.619 | **0/20** | **8/53** | **6/52** | 29.8 |
| `antmicro_usbc_pd` | power_smps_usbc_pd | 124/4L | Electronics_AI (A1) | False | 57.52 | 0.0 | 328 | 4.714/19.074 | **2/9** | **6/53** | **12/52** | None |
| `antmicro_usbc_pd` | power_smps_usbc_pd | 124/4L | EAI + kistack Local (A2) | False | 57.75 | 0.0 | 334 | 4.714/19.074 | **2/10** | **5/53** | **13/52** | None |
| `electroniccats_catsniffer` | rf_multiband_wireless | 100/4L | Human Expert | False | 68.22 | 0.0 | 188 | 2.97/4.948 | **5/43** | **0/48** | **6/150** | 64.39 |
| `electroniccats_catsniffer` | rf_multiband_wireless | 100/4L | Electronics_AI (A1) | False | 72.98 | 0.0 | 115 | 1.49/3.297 | **5/42** | **1/48** | **42/150** | 76.69 |
| `electroniccats_catsniffer` | rf_multiband_wireless | 100/4L | EAI + kistack Local (A2) | False | 82.08 | 0.0 | 116 | 1.49/3.297 | **2/42** | **1/48** | **35/150** | 76.69 |
| `cardio_ecg_frontend` | precision_analog_afe | 61/2L | Human Expert | False | 73.29 | 0.0 | 56 | 3.507/4.518 | **5/14** | **0/17** | **2/28** | 93.67 |
| `cardio_ecg_frontend` | precision_analog_afe | 61/2L | Electronics_AI (A1) | True | 77.16 | 0.0 | 27 | 1.409/2.356 | **3/14** | **0/17** | **12/28** | 99.84 |
| `cardio_ecg_frontend` | precision_analog_afe | 61/2L | EAI + kistack Local (A2) | True | 90.68 | 0.0 | 27 | 1.409/2.356 | **3/14** | **0/17** | **12/28** | 99.84 |

## 2. Routing Coverage, DRC & Helper Timing Breakdown (Phase 0 Worker Decision Gate)

| Board | Run | Coverage | Unrouted | Vias | Router DRC | Total (s) | Helper (s) | Freerouting (s) | Helper % | Worker Warranted (>=15%)? |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `glasgow_fpga` | A1 (EAI Placed + Routed) | 38.46% | 208 | 0 | 0 | 148.12 | 37.5 | 65.09 | 25.3% | True |
| `glasgow_fpga` | B2 (Expert Placed + EAI Routed) | 53.85% | 156 | 0 | 0 | 137.03 | 26.29 | 64.53 | 19.2% | True |
| `ch32v305_uac2_dac` | A1 (EAI Placed + Routed) | 61.11% | 84 | 28 | 0 | 82.19 | 11.02 | 66.52 | 13.4% | False |
| `ch32v305_uac2_dac` | B2 (Expert Placed + EAI Routed) | 75.0% | 54 | 31 | 0 | 88.95 | 11.98 | 70.83 | 13.5% | False |
| `adum3165_usb_isolator` | B2 (Expert Placed + EAI Routed) | 94.86% | 9 | 62 | 0 | 131.12 | 46.99 | 68.36 | 35.8% | True |
| `antmicro_usbc_pd` | B2 (Expert Placed + EAI Routed) | 45.77% | 141 | 1 | 0 | 104.02 | 27.38 | 67.33 | 26.3% | True |
| `electroniccats_catsniffer` | A1 (EAI Placed + Routed) | 69.76% | 75 | 135 | 0 | 144.51 | 39.12 | 64.95 | 27.1% | True |
| `electroniccats_catsniffer` | B2 (Expert Placed + EAI Routed) | 74.6% | 63 | 53 | 0 | 92.83 | 24.19 | 63.62 | 26.1% | True |
| `cardio_ecg_frontend` | A1 (EAI Placed + Routed) | 60.95% | 41 | 2 | 0 | 77.55 | 9.6 | 63.2 | 12.4% | False |
| `cardio_ecg_frontend` | B2 (Expert Placed + EAI Routed) | 64.76% | 37 | 1 | 0 | 76.36 | 8.38 | 63.17 | 11.0% | False |
