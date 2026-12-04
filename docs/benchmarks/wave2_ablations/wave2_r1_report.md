# Wave 1 Benchmark Run: `wave2_r1` (`git @ 604cf9a`)

- **Suite:** `u1_u2_rp2040` (11 boards) | **Router timeout:** `120s` | **SA flags:** `None`
- **U1+U2 Summary:** mean coverage = `67.62%`, median coverage = `70.08%`, EAI median `lint_raw` = `71.5` vs Human median = `65.67`
- **Stop-Rule Check (Condition 3):** `revert_triggered = False` (drops > 2pp: `[{'board_id': 'daniestevez_adf4158', 'baseline_pct': 92.78, 'new_pct': 90.72, 'delta_pp': -2.06}]`), `lint_floor_ok = True`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | `blocks` | 0/133 | 45.9% | 1 | 33.24 | 66.96 | 25.4% | 96.5% | 90.0% | 1228 | 60.9 / 311.7 |
| U1 | `ch32v305_uac2_dac` | `baseline` | 0/56 | 64.3% | 0 | 52.98 | 90.01 | 15.2% | 100.0% | 96.4% | 738 | 73.1 / 232.5 |
| U1 | `adum3165_usb_isolator` | `baseline` | 10/24 | 93.1% | 1 | 72.95 | 76.69 | 6.8% | 96.3% | 100.0% | 432 | 39.7 / 180.0 |
| U1 | `antmicro_usbc_pd` | `baseline` | 6/41 | 77.7% | 2 | 50.2 | 59.96 | 38.5% | 84.9% | 100.0% | 342 | 61.8 / 271.4 |
| U1 | `electroniccats_catsniffer` | `baseline` | 18/103 | 75.8% | 1 | 55.45 | 47.27 | 9.3% | 100.0% | 95.1% | 1044 | 61.0 / 326.8 |
| U1 | `cardio_ecg_frontend` | `baseline` | 0/28 | 61.9% | 0 | 52.5 | 89.06 | 3.6% | 88.2% | 100.0% | 338 | 33.7 / 157.0 |
| U2 | `antmicro_lvds_adapter` | `baseline_s2` | 69/132 | 28.1% | 0 | 23.82 | 76.04 | 15.2% | 100.0% | 100.0% | 1451 | 84.7 / 254.3 |
| U2 | `daniestevez_adf4158` | `baseline` | 13/29 | 90.7% | 0 | 85.09 | 98.63 | 6.2% | 100.0% | 100.0% | 409 | 42.5 / 273.7 |
| U2 | `dangerousprototypes_buspirate6` | `blocks` | 63/153 | 42.4% | 0 | 34.33 | 52.11 | 3.6% | 100.0% | 100.0% | 3362 | 199.1 / 626.8 |
| U2 | `hugoyhu_sl21a_hub` | `blocks_s2` | 1/13 | 96.3% | 0 | 69.78 | 25.89 | 14.3% | 100.0% | 87.5% | 340 | 11.4 / 1047.3 |
| RP2040 | `rp2040_mini_sdr` | `combined` | 28/28 | 96.2% | 0 | 83.51 | 48.12 | 0.0% | 100.0% | 95.0% | 452 | 27.0 / 286.3 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | FAIL | 84.36 | 124 | 38 | 0/7 (0%) |
| U1 | `ch32v305_uac2_dac` | PASS | 86.64 | 48 | 10 | 0/5 (0%) |
| U1 | `adum3165_usb_isolator` | PASS | 89.54 | 26 | 3 | 0/3 (0%) |
| U1 | `antmicro_usbc_pd` | PASS | 83.03 | 18 | 20 | 2/3 (67%) |
| U1 | `electroniccats_catsniffer` | PASS | 84.95 | 89 | 14 | 3/7 (43%) |
| U1 | `cardio_ecg_frontend` | PASS | 88.42 | 29 | 1 | 0/1 (0%) |
| U2 | `antmicro_lvds_adapter` | PASS | 88.46 | 143 | 18 | 0/6 (0%) |
| U2 | `daniestevez_adf4158` | PASS | 95.31 | 12 | 2 | 1/3 (33%) |
| U2 | `dangerousprototypes_buspirate6` | PASS | 85.32 | 856 | 11 | 1/27 (4%) |
| U2 | `hugoyhu_sl21a_hub` | PASS | 79.22 | 30 | 2 | 0/1 (0%) |
| RP2040 | `rp2040_mini_sdr` | PASS | 90.07 | 11 | 0 | 1/3 (33%) |

## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)

| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |
| :--- | :---: | :---: | :---: |
| `two_layer_return_gap` | 18 (0c / 18w) | 3 (0c / 3w) | +15 (+0c) |
| `signal_under_crystal` | 1 (1c / 0w) | 0 (0c / 0w) | +1 (+1c) |
| `return_via` | 17 (0c / 17w) | 10 (0c / 10w) | +7 (+0c) |
| `ground_tie_missing` | 5 (0c / 5w) | 1 (0c / 1w) | +4 (+0c) |
| `fb_near_sw` | 2 (1c / 1w) | 1 (1c / 0w) | +1 (+0c) |
| `two_layer_gnd_fragmented` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `mounting_hole_copper_clearance` | 8 (8c / 0w) | 8 (8c / 0w) | +0 (+0c) |
| `thermal_pad_via_paste_wicking` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `switch_node_inner_or_oversized` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `reference_change_stitch_cap` | 7 (0c / 7w) | 12 (0c / 12w) | -5 (+0c) |
| `esd_to_connector` | 3 (0c / 3w) | 8 (0c / 8w) | -5 (+0c) |
| `fb_under_inductor` | 0 (0c / 0w) | 1 (1c / 0w) | -1 (-1c) |
| `reference_split_crossing` | 2 (2c / 0w) | 4 (4c / 0w) | -2 (-2c) |
| `decap_loop` | 3 (0c / 3w) | 15 (5c / 10w) | -12 (-5c) |
