# Wave 1 Benchmark Run: `G3c` (`git @ dc40b37`)

- **Suite:** `u1_u2` (10 boards) | **Router timeout:** `120s` | **SA flags:** `{'via_gap_3site': True}`
- **U1+U2 Summary:** mean coverage = `63.6%`, median coverage = `67.1%`, EAI median `lint_raw` = `49.17` vs Human median = `65.67`
- **Stop-Rule Check (Condition 3):** `revert_triggered = True` (drops > 2pp: `[{'board_id': 'glasgow_fpga', 'baseline_pct': 41.42, 'new_pct': 39.05, 'delta_pp': -2.37}, {'board_id': 'ch32v305_uac2_dac', 'baseline_pct': 64.35, 'new_pct': 58.8, 'delta_pp': -5.55}, {'board_id': 'adum3165_usb_isolator', 'baseline_pct': 93.14, 'new_pct': 89.71, 'delta_pp': -3.43}, {'board_id': 'cardio_ecg_frontend', 'baseline_pct': 55.24, 'new_pct': 42.86, 'delta_pp': -12.38}, {'board_id': 'hugoyhu_sl21a_hub', 'baseline_pct': 96.26, 'new_pct': 93.46, 'delta_pp': -2.8}]`), `lint_floor_ok = True`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | `baseline` | 0/133 | 39.1% | 0 | 30.38 | 65.62 | 29.1% | 94.8% | 92.5% | 1707 | 65.9 / 369.8 |
| U1 | `ch32v305_uac2_dac` | `baseline` | 6/56 | 58.8% | 0 | 47.7 | 47.56 | 15.2% | 100.0% | 100.0% | 734 | 71.6 / 196.0 |
| U1 | `adum3165_usb_isolator` | `baseline_s2` | 9/24 | 89.7% | 1 | 69.84 | 34.61 | 2.3% | 96.3% | 100.0% | 510 | 35.2 / 157.1 |
| U1 | `antmicro_usbc_pd` | `baseline_s2` | 12/41 | 80.4% | 2 | 55.53 | 47.2 | 17.3% | 92.5% | 100.0% | 463 | 54.7 / 265.7 |
| U1 | `electroniccats_catsniffer` | `baseline` | 40/103 | 75.4% | 4 | 44.48 | 50.79 | 4.0% | 100.0% | 100.0% | 1033 | 46.2 / 341.8 |
| U1 | `cardio_ecg_frontend` | `baseline` | 0/28 | 42.9% | 0 | 38.27 | 86.49 | 3.6% | 100.0% | 100.0% | 341 | 31.3 / 58.8 |
| U2 | `antmicro_lvds_adapter` | `blocks` | 85/132 | 21.5% | 0 | 18.46 | 92.22 | 17.8% | 98.3% | 100.0% | 1358 | 101.7 / 274.4 |
| U2 | `daniestevez_adf4158` | `baseline_s2` | 8/29 | 93.3% | 0 | 81.94 | 88.56 | 31.8% | 100.0% | 100.0% | 445 | 40.0 / 275.7 |
| U2 | `dangerousprototypes_buspirate6` | `blocks` | 47/153 | 41.5% | 0 | 33.68 | 43.94 | 2.4% | 97.8% | 98.2% | 3663 | 251.5 / 622.2 |
| U2 | `hugoyhu_sl21a_hub` | `baseline` | 6/13 | 93.5% | 0 | 69.5 | 20.11 | 14.3% | 100.0% | 85.7% | 318 | 15.1 / 556.2 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | PASS | 82.94 | 170 | 45 | 0/7 (0%) |
| U1 | `ch32v305_uac2_dac` | PASS | 85.74 | 38 | 10 | 1/5 (20%) |
| U1 | `adum3165_usb_isolator` | PASS | 89.15 | 30 | 1 | 0/3 (0%) |
| U1 | `antmicro_usbc_pd` | PASS | 87.08 | 25 | 9 | 0/3 (0%) |
| U1 | `electroniccats_catsniffer` | PASS | 86.47 | 83 | 6 | 2/7 (29%) |
| U1 | `cardio_ecg_frontend` | PASS | 91.69 | 22 | 1 | 0/1 (0%) |
| U2 | `antmicro_lvds_adapter` | PASS | 89.36 | 131 | 21 | 0/6 (0%) |
| U2 | `daniestevez_adf4158` | PASS | 90.8 | 15 | 7 | 0/3 (0%) |
| U2 | `dangerousprototypes_buspirate6` | PASS | 85.54 | 776 | 7 | 0/27 (0%) |
| U2 | `hugoyhu_sl21a_hub` | PASS | 80.63 | 22 | 2 | 0/1 (0%) |

## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)

| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |
| :--- | :---: | :---: | :---: |
| `reference_split_crossing` | 8 (8c / 0w) | 4 (4c / 0w) | +4 (+4c) |
| `signal_under_crystal` | 3 (2c / 1w) | 0 (0c / 0w) | +3 (+2c) |
| `two_layer_return_gap` | 21 (0c / 21w) | 3 (0c / 3w) | +18 (+0c) |
| `return_via` | 16 (0c / 16w) | 10 (0c / 10w) | +6 (+0c) |
| `ground_tie_missing` | 3 (0c / 3w) | 1 (0c / 1w) | +2 (+0c) |
| `two_layer_gnd_fragmented` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `mounting_hole_copper_clearance` | 8 (8c / 0w) | 8 (8c / 0w) | +0 (+0c) |
| `thermal_pad_via_paste_wicking` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `switch_node_inner_or_oversized` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `esd_to_connector` | 1 (0c / 1w) | 8 (0c / 8w) | -7 (+0c) |
| `reference_change_stitch_cap` | 4 (0c / 4w) | 12 (0c / 12w) | -8 (+0c) |
| `fb_near_sw` | 1 (0c / 1w) | 1 (1c / 0w) | +0 (-1c) |
| `fb_under_inductor` | 0 (0c / 0w) | 1 (1c / 0w) | -1 (-1c) |
| `decap_loop` | 3 (0c / 3w) | 15 (5c / 10w) | -12 (-5c) |
