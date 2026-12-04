# Wave 1 Benchmark Run: `G3d` (`git @ dc40b37`)

- **Suite:** `u1_u2` (10 boards) | **Router timeout:** `120s` | **SA flags:** `{'via_gap_weight': 6.0}`
- **U1+U2 Summary:** mean coverage = `63.92%`, median coverage = `67.25%`, EAI median `lint_raw` = `72.94` vs Human median = `65.67`
- **Stop-Rule Check (Condition 3):** `revert_triggered = True` (drops > 2pp: `[{'board_id': 'glasgow_fpga', 'baseline_pct': 41.42, 'new_pct': 39.35, 'delta_pp': -2.07}, {'board_id': 'ch32v305_uac2_dac', 'baseline_pct': 64.35, 'new_pct': 60.65, 'delta_pp': -3.7}, {'board_id': 'daniestevez_adf4158', 'baseline_pct': 92.78, 'new_pct': 87.63, 'delta_pp': -5.15}]`), `lint_floor_ok = True`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | `blocks` | 0/133 | 39.4% | 3 | 23.65 | 66.96 | 32.7% | 94.8% | 92.7% | 1702 | 61.2 / 343.4 |
| U1 | `ch32v305_uac2_dac` | `baseline_s2` | 9/56 | 60.7% | 0 | 50.84 | 89.4 | 18.2% | 100.0% | 100.0% | 727 | 67.7 / 208.7 |
| U1 | `adum3165_usb_isolator` | `combined_s2` | 14/24 | 92.0% | 1 | 68.33 | 27.9 | 6.8% | 96.3% | 100.0% | 451 | 35.5 / 164.5 |
| U1 | `antmicro_usbc_pd` | `baseline` | 9/41 | 73.9% | 2 | 46.24 | 31.79 | 38.5% | 90.6% | 100.0% | 510 | 53.9 / 293.0 |
| U1 | `electroniccats_catsniffer` | `blocks` | 68/103 | 76.2% | 4 | 46.41 | 78.93 | 1.3% | 100.0% | 100.0% | 1080 | 47.4 / 306.1 |
| U1 | `cardio_ecg_frontend` | `rigid` | 1/28 | 58.1% | 0 | 51.04 | 83.85 | 10.7% | 100.0% | 100.0% | 374 | 27.7 / 149.3 |
| U2 | `antmicro_lvds_adapter` | `combined_s2` | 120/132 | 13.0% | 0 | 11.26 | 99.13 | 16.9% | 100.0% | 100.0% | 1556 | 92.7 / 257.2 |
| U2 | `daniestevez_adf4158` | `baseline` | 10/29 | 87.6% | 0 | 77.03 | 99.89 | 28.1% | 100.0% | 100.0% | 439 | 42.6 / 267.2 |
| U2 | `dangerousprototypes_buspirate6` | `baseline` | 62/153 | 39.3% | 0 | 31.61 | 43.67 | 2.6% | 97.8% | 96.5% | 3793 | 180.5 / 645.7 |
| U2 | `hugoyhu_sl21a_hub` | `blocks` | 1/13 | 99.1% | 0 | 77.4 | 19.79 | 0.0% | 100.0% | 100.0% | 321 | 13.2 / 955.5 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | FAIL | 83.13 | 151 | 46 | 0/7 (0%) |
| U1 | `ch32v305_uac2_dac` | PASS | 87.78 | 47 | 12 | 0/5 (0%) |
| U1 | `adum3165_usb_isolator` | PASS | 86.17 | 29 | 3 | 0/3 (0%) |
| U1 | `antmicro_usbc_pd` | PASS | 81.21 | 31 | 20 | 1/3 (33%) |
| U1 | `electroniccats_catsniffer` | PASS | 88.3 | 85 | 2 | 1/7 (14%) |
| U1 | `cardio_ecg_frontend` | PASS | 90.6 | 32 | 3 | 0/1 (0%) |
| U2 | `antmicro_lvds_adapter` | PASS | 89.88 | 153 | 20 | 0/6 (0%) |
| U2 | `daniestevez_adf4158` | PASS | 90.86 | 18 | 9 | 0/3 (0%) |
| U2 | `dangerousprototypes_buspirate6` | PASS | 84.93 | 933 | 8 | 1/27 (4%) |
| U2 | `hugoyhu_sl21a_hub` | PASS | 83.47 | 25 | 0 | 0/1 (0%) |

## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)

| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |
| :--- | :---: | :---: | :---: |
| `two_layer_return_gap` | 16 (0c / 16w) | 3 (0c / 3w) | +13 (+0c) |
| `reference_split_crossing` | 5 (5c / 0w) | 4 (4c / 0w) | +1 (+1c) |
| `signal_under_crystal` | 1 (1c / 0w) | 0 (0c / 0w) | +1 (+1c) |
| `return_via` | 18 (0c / 18w) | 10 (0c / 10w) | +8 (+0c) |
| `ground_tie_missing` | 3 (0c / 3w) | 1 (0c / 1w) | +2 (+0c) |
| `two_layer_gnd_fragmented` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `analog_thermal_proximity` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `mounting_hole_copper_clearance` | 8 (8c / 0w) | 8 (8c / 0w) | +0 (+0c) |
| `thermal_pad_via_paste_wicking` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `switch_node_inner_or_oversized` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `esd_to_connector` | 5 (0c / 5w) | 8 (0c / 8w) | -3 (+0c) |
| `reference_change_stitch_cap` | 8 (0c / 8w) | 12 (0c / 12w) | -4 (+0c) |
| `fb_near_sw` | 1 (0c / 1w) | 1 (1c / 0w) | +0 (-1c) |
| `fb_under_inductor` | 0 (0c / 0w) | 1 (1c / 0w) | -1 (-1c) |
| `decap_loop` | 8 (1c / 7w) | 15 (5c / 10w) | -7 (-4c) |
