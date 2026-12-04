# Wave 1 Benchmark Run: `G1_r1` (`git @ 6916568`)

- **Suite:** `u1_u2` (10 boards) | **Router timeout:** `120s` | **SA flags:** `None`
- **U1+U2 Summary:** mean coverage = `62.16%`, median coverage = `65.22%`, EAI median `lint_raw` = `75.03` vs Human median = `65.67`
- **Stop-Rule Check (Condition 3):** `revert_triggered = True` (drops > 2pp: `[{'board_id': 'antmicro_usbc_pd', 'baseline_pct': 74.23, 'new_pct': 69.62, 'delta_pp': -4.61}, {'board_id': 'electroniccats_catsniffer', 'baseline_pct': 73.39, 'new_pct': 45.56, 'delta_pp': -27.83}]`), `lint_floor_ok = True`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | `baseline` | 0/133 | 42.0% | 0 | 33.54 | 66.96 | 25.4% | 98.3% | 90.0% | 1583 | 55.1 / 516.3 |
| U1 | `ch32v305_uac2_dac` | `baseline` | 0/56 | 67.6% | 0 | 55.6 | 94.43 | 12.1% | 100.0% | 96.4% | 738 | 65.2 / 305.8 |
| U1 | `adum3165_usb_isolator` | `baseline` | 10/24 | 92.6% | 1 | 73.15 | 76.69 | 2.3% | 96.3% | 100.0% | 431 | 30.8 / 230.2 |
| U1 | `antmicro_usbc_pd` | `baseline` | 8/41 | 69.6% | 2 | 46.8 | 50.4 | 26.9% | 94.3% | 100.0% | 425 | 48.5 / 412.9 |
| U1 | `electroniccats_catsniffer` | `baseline` | 19/103 | 45.6% | 1 | 34.94 | 100.0 | 5.3% | 100.0% | 92.7% | 1044 | 41.0 / 498.8 |
| U1 | `cardio_ecg_frontend` | `rigid` | 1/28 | 62.9% | 0 | 55.59 | 85.19 | 10.7% | 100.0% | 100.0% | 368 | 24.7 / 132.3 |
| U2 | `antmicro_lvds_adapter` | `baseline` | 69/132 | 10.6% | 3 | 7.11 | 95.82 | 14.4% | 100.0% | 100.0% | 1552 | 94.6 / 215.2 |
| U2 | `daniestevez_adf4158` | `blocks_s2` | 6/29 | 94.3% | 0 | 85.13 | 73.37 | 6.2% | 100.0% | 100.0% | 469 | 57.1 / 341.5 |
| U2 | `dangerousprototypes_buspirate6` | `baseline` | 61/153 | 41.1% | 0 | 33.59 | 52.11 | 1.0% | 100.0% | 98.1% | 3683 | 278.4 / 655.0 |
| U2 | `hugoyhu_sl21a_hub` | `blocks_s2` | 1/13 | 95.3% | 0 | 70.33 | 24.85 | 7.1% | 100.0% | 87.5% | 340 | 13.8 / 974.2 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | PASS | 84.53 | 112 | 38 | 0/7 (0%) |
| U1 | `ch32v305_uac2_dac` | PASS | 86.59 | 48 | 8 | 0/5 (0%) |
| U1 | `adum3165_usb_isolator` | PASS | 90.12 | 26 | 1 | 0/3 (0%) |
| U1 | `antmicro_usbc_pd` | PASS | 85.4 | 25 | 14 | 0/3 (0%) |
| U1 | `electroniccats_catsniffer` | PASS | 87.89 | 90 | None | 3/7 (43%) |
| U1 | `cardio_ecg_frontend` | PASS | 91.12 | 32 | 3 | 0/1 (0%) |
| U2 | `antmicro_lvds_adapter` | PASS | 90.22 | 156 | 17 | 0/6 (0%) |
| U2 | `daniestevez_adf4158` | PASS | 92.63 | 21 | 2 | 0/3 (0%) |
| U2 | `dangerousprototypes_buspirate6` | PASS | 85.58 | 988 | 3 | 0/27 (0%) |
| U2 | `hugoyhu_sl21a_hub` | PASS | 80.18 | 30 | 1 | 0/1 (0%) |

## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)

| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |
| :--- | :---: | :---: | :---: |
| `two_layer_return_gap` | 15 (0c / 15w) | 3 (0c / 3w) | +12 (+0c) |
| `return_via` | 16 (0c / 16w) | 10 (0c / 10w) | +6 (+0c) |
| `fb_near_sw` | 2 (1c / 1w) | 1 (1c / 0w) | +1 (+0c) |
| `two_layer_gnd_fragmented` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `buck_hot_loop` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `mounting_hole_copper_clearance` | 8 (8c / 0w) | 8 (8c / 0w) | +0 (+0c) |
| `ground_tie_missing` | 1 (0c / 1w) | 1 (0c / 1w) | +0 (+0c) |
| `thermal_pad_via_paste_wicking` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `switch_node_inner_or_oversized` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `esd_to_connector` | 3 (0c / 3w) | 8 (0c / 8w) | -5 (+0c) |
| `reference_change_stitch_cap` | 1 (0c / 1w) | 12 (0c / 12w) | -11 (+0c) |
| `fb_under_inductor` | 0 (0c / 0w) | 1 (1c / 0w) | -1 (-1c) |
| `reference_split_crossing` | 2 (2c / 0w) | 4 (4c / 0w) | -2 (-2c) |
| `decap_loop` | 3 (0c / 3w) | 15 (5c / 10w) | -12 (-5c) |
