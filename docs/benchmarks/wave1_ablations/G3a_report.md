# Wave 1 Benchmark Run: `G3a` (`git @ dc40b37`)

- **Suite:** `u1_u2` (10 boards) | **Router timeout:** `120s` | **SA flags:** `{'front_blockers_all_movable': True}`
- **U1+U2 Summary:** mean coverage = `63.39%`, median coverage = `68.32%`, EAI median `lint_raw` = `64.85` vs Human median = `65.67`
- **Stop-Rule Check (Condition 3):** `revert_triggered = True` (drops > 2pp: `[{'board_id': 'glasgow_fpga', 'baseline_pct': 41.42, 'new_pct': 37.87, 'delta_pp': -3.55}, {'board_id': 'ch32v305_uac2_dac', 'baseline_pct': 64.35, 'new_pct': 62.04, 'delta_pp': -2.31}, {'board_id': 'adum3165_usb_isolator', 'baseline_pct': 93.14, 'new_pct': 90.29, 'delta_pp': -2.85}, {'board_id': 'cardio_ecg_frontend', 'baseline_pct': 55.24, 'new_pct': 30.48, 'delta_pp': -24.76}]`), `lint_floor_ok = True`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | `blocks_s2` | 0/133 | 37.9% | 0 | 30.31 | 66.92 | 22.4% | 98.3% | 91.7% | 1724 | 59.8 / 370.1 |
| U1 | `ch32v305_uac2_dac` | `combined_s2` | 36/56 | 62.0% | 0 | 52.2 | 81.55 | 9.1% | 97.7% | 100.0% | 768 | 70.7 / 203.0 |
| U1 | `adum3165_usb_isolator` | `combined_s2` | 16/24 | 90.3% | 1 | 70.59 | 62.78 | 2.3% | 96.3% | 100.0% | 479 | 32.5 / 138.0 |
| U1 | `antmicro_usbc_pd` | `baseline` | 6/41 | 86.9% | 2 | 56.83 | 21.02 | 15.4% | 90.6% | 100.0% | 408 | 58.9 / 356.1 |
| U1 | `electroniccats_catsniffer` | `baseline` | 38/103 | 74.6% | 0 | 59.28 | 44.46 | 9.3% | 97.9% | 97.4% | 979 | 40.4 / 395.9 |
| U1 | `cardio_ecg_frontend` | `baseline` | 2/28 | 30.5% | 0 | 26.74 | 78.03 | 0.0% | 100.0% | 100.0% | 386 | 30.0 / 65.8 |
| U2 | `antmicro_lvds_adapter` | `baseline` | 81/132 | 18.3% | 2 | 13.72 | 100.0 | 5.9% | 100.0% | 100.0% | 1429 | 81.0 / 271.2 |
| U2 | `daniestevez_adf4158` | `baseline_s2` | 5/29 | 96.9% | 1 | 83.58 | 99.45 | 6.2% | 100.0% | 100.0% | 378 | 39.5 / 270.0 |
| U2 | `dangerousprototypes_buspirate6` | `baseline` | 84/153 | 40.2% | 0 | 31.89 | 41.53 | 4.1% | 98.9% | 94.3% | 3732 | 171.2 / 517.7 |
| U2 | `hugoyhu_sl21a_hub` | `blocks_s2` | 1/13 | 96.3% | 0 | 69.78 | 25.89 | 14.3% | 100.0% | 87.5% | 340 | 13.6 / 956.8 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | PASS | 84.65 | 190 | 31 | 0/7 (0%) |
| U1 | `ch32v305_uac2_dac` | PASS | 87.97 | 47 | 6 | 1/5 (20%) |
| U1 | `adum3165_usb_isolator` | PASS | 89.42 | 25 | 1 | 1/3 (33%) |
| U1 | `antmicro_usbc_pd` | PASS | 83.72 | 33 | 8 | 0/3 (0%) |
| U1 | `electroniccats_catsniffer` | PASS | 84.2 | 84 | 14 | 0/7 (0%) |
| U1 | `cardio_ecg_frontend` | PASS | 90.61 | 41 | 0 | 0/1 (0%) |
| U2 | `antmicro_lvds_adapter` | PASS | 92.42 | 123 | None | 0/6 (0%) |
| U2 | `daniestevez_adf4158` | PASS | 96.12 | 6 | 2 | 0/3 (0%) |
| U2 | `dangerousprototypes_buspirate6` | PASS | 83.93 | 914 | 12 | 3/27 (11%) |
| U2 | `hugoyhu_sl21a_hub` | PASS | 79.22 | 30 | 2 | 0/1 (0%) |

## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)

| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |
| :--- | :---: | :---: | :---: |
| `fb_under_inductor` | 5 (5c / 0w) | 1 (1c / 0w) | +4 (+4c) |
| `reference_split_crossing` | 6 (6c / 0w) | 4 (4c / 0w) | +2 (+2c) |
| `two_layer_return_gap` | 20 (0c / 20w) | 3 (0c / 3w) | +17 (+0c) |
| `return_via` | 14 (0c / 14w) | 10 (0c / 10w) | +4 (+0c) |
| `ground_tie_missing` | 3 (0c / 3w) | 1 (0c / 1w) | +2 (+0c) |
| `two_layer_gnd_fragmented` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `analog_thermal_proximity` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `mounting_hole_copper_clearance` | 8 (8c / 0w) | 8 (8c / 0w) | +0 (+0c) |
| `fb_near_sw` | 1 (1c / 0w) | 1 (1c / 0w) | +0 (+0c) |
| `thermal_pad_via_paste_wicking` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `switch_node_inner_or_oversized` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `reference_change_stitch_cap` | 8 (0c / 8w) | 12 (0c / 12w) | -4 (+0c) |
| `esd_to_connector` | 3 (0c / 3w) | 8 (0c / 8w) | -5 (+0c) |
| `decap_loop` | 1 (1c / 0w) | 15 (5c / 10w) | -14 (-4c) |
