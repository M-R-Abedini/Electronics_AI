# Wave 1 Benchmark Run: `G3b` (`git @ dc40b37`)

- **Suite:** `u1_u2` (10 boards) | **Router timeout:** `120s` | **SA flags:** `{'front_blockers_all_movable': True, 'front_ic_mutual_scale': 0.5}`
- **U1+U2 Summary:** mean coverage = `63.1%`, median coverage = `66.85%`, EAI median `lint_raw` = `62.66` vs Human median = `65.67`
- **Stop-Rule Check (Condition 3):** `revert_triggered = True` (drops > 2pp: `[{'board_id': 'adum3165_usb_isolator', 'baseline_pct': 93.14, 'new_pct': 90.29, 'delta_pp': -2.85}, {'board_id': 'electroniccats_catsniffer', 'baseline_pct': 73.39, 'new_pct': 69.35, 'delta_pp': -4.04}, {'board_id': 'cardio_ecg_frontend', 'baseline_pct': 55.24, 'new_pct': 30.48, 'delta_pp': -24.76}]`), `lint_floor_ok = True`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | `combined_s2` | 0/133 | 41.4% | 0 | 33.04 | 66.96 | 20.6% | 96.5% | 89.7% | 2017 | 53.8 / 371.4 |
| U1 | `ch32v305_uac2_dac` | `combined` | 32/56 | 64.3% | 0 | 53.7 | 85.37 | 4.5% | 97.7% | 100.0% | 745 | 68.6 / 260.5 |
| U1 | `adum3165_usb_isolator` | `combined` | 15/24 | 90.3% | 1 | 70.15 | 58.37 | 4.5% | 96.3% | 100.0% | 462 | 34.8 / 143.9 |
| U1 | `antmicro_usbc_pd` | `baseline` | 7/41 | 85.4% | 2 | 52.98 | 16.54 | 38.5% | 86.8% | 100.0% | 466 | 62.1 / 285.9 |
| U1 | `electroniccats_catsniffer` | `baseline` | 34/103 | 69.3% | 0 | 57.12 | 45.9 | 7.3% | 100.0% | 100.0% | 1109 | 50.2 / 280.6 |
| U1 | `cardio_ecg_frontend` | `baseline` | 2/28 | 30.5% | 0 | 26.74 | 78.03 | 0.0% | 100.0% | 100.0% | 386 | 36.3 / 65.8 |
| U2 | `antmicro_lvds_adapter` | `reserve` | 117/132 | 17.0% | 0 | 14.82 | 100.0 | 18.6% | 98.3% | 100.0% | 1660 | 99.7 / 189.4 |
| U2 | `daniestevez_adf4158` | `baseline` | 8/29 | 95.9% | 0 | 86.92 | 97.78 | 15.6% | 100.0% | 100.0% | 361 | 39.8 / 255.5 |
| U2 | `dangerousprototypes_buspirate6` | `baseline` | 60/153 | 40.6% | 0 | 32.95 | 52.11 | 5.3% | 100.0% | 94.7% | 4154 | 241.8 / 626.2 |
| U2 | `hugoyhu_sl21a_hub` | `blocks_s2` | 1/13 | 96.3% | 0 | 69.78 | 25.89 | 14.3% | 100.0% | 87.5% | 340 | 13.8 / 956.8 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | PASS | 84.37 | 183 | 31 | 0/7 (0%) |
| U1 | `ch32v305_uac2_dac` | PASS | 87.5 | 45 | 3 | 1/5 (20%) |
| U1 | `adum3165_usb_isolator` | PASS | 89.02 | 25 | 2 | 0/3 (0%) |
| U1 | `antmicro_usbc_pd` | PASS | 80.7 | 27 | 20 | 1/3 (33%) |
| U1 | `electroniccats_catsniffer` | PASS | 86.33 | 112 | 11 | 2/7 (29%) |
| U1 | `cardio_ecg_frontend` | PASS | 90.61 | 41 | 0 | 0/1 (0%) |
| U2 | `antmicro_lvds_adapter` | PASS | 90.41 | 127 | 22 | 1/6 (17%) |
| U2 | `daniestevez_adf4158` | PASS | 92.94 | 15 | 5 | 0/3 (0%) |
| U2 | `dangerousprototypes_buspirate6` | PASS | 85.4 | 993 | 16 | 0/27 (0%) |
| U2 | `hugoyhu_sl21a_hub` | PASS | 79.22 | 30 | 2 | 0/1 (0%) |

## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)

| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |
| :--- | :---: | :---: | :---: |
| `reference_split_crossing` | 6 (6c / 0w) | 4 (4c / 0w) | +2 (+2c) |
| `fb_under_inductor` | 3 (3c / 0w) | 1 (1c / 0w) | +2 (+2c) |
| `two_layer_return_gap` | 18 (0c / 18w) | 3 (0c / 3w) | +15 (+0c) |
| `return_via` | 17 (0c / 17w) | 10 (0c / 10w) | +7 (+0c) |
| `signal_under_crystal` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `two_layer_gnd_fragmented` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `mounting_hole_copper_clearance` | 8 (8c / 0w) | 8 (8c / 0w) | +0 (+0c) |
| `ground_tie_missing` | 1 (0c / 1w) | 1 (0c / 1w) | +0 (+0c) |
| `reference_change_stitch_cap` | 11 (0c / 11w) | 12 (0c / 12w) | -1 (+0c) |
| `thermal_pad_via_paste_wicking` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `switch_node_inner_or_oversized` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `esd_to_connector` | 6 (0c / 6w) | 8 (0c / 8w) | -2 (+0c) |
| `fb_near_sw` | 1 (0c / 1w) | 1 (1c / 0w) | +0 (-1c) |
| `decap_loop` | 1 (0c / 1w) | 15 (5c / 10w) | -14 (-5c) |
