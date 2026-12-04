# Wave 1 Benchmark Run: `final_w1` (`git @ ac0838c`)

- **Suite:** `u1_u2_rp2040` (11 boards) | **Router timeout:** `120s` | **SA flags:** `None`
- **U1+U2 Summary:** mean coverage = `66.22%`, median coverage = `70.08%`, EAI median `lint_raw` = `71.82` vs Human median = `65.67`
- **Stop-Rule Check (Condition 3):** `revert_triggered = False` (drops > 2pp: `[]`), `lint_floor_ok = True`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | `baseline` | 0/133 | 41.4% | 0 | 33.08 | 66.96 | 25.4% | 98.3% | 90.0% | 1592 | 70.2 / 368.2 |
| U1 | `ch32v305_uac2_dac` | `baseline` | 0/56 | 64.3% | 0 | 52.98 | 90.01 | 15.2% | 100.0% | 96.4% | 738 | 67.9 / 232.5 |
| U1 | `adum3165_usb_isolator` | `baseline` | 10/24 | 93.1% | 1 | 72.95 | 76.69 | 6.8% | 96.3% | 100.0% | 432 | 37.8 / 180.0 |
| U1 | `antmicro_usbc_pd` | `baseline` | 8/41 | 81.5% | 2 | 53.91 | 36.64 | 26.9% | 94.3% | 100.0% | 425 | 55.2 / 272.3 |
| U1 | `electroniccats_catsniffer` | `baseline` | 18/103 | 75.8% | 1 | 55.45 | 47.27 | 9.3% | 100.0% | 95.1% | 1044 | 48.8 / 326.8 |
| U1 | `cardio_ecg_frontend` | `rigid` | 1/28 | 55.2% | 0 | 46.83 | 87.35 | 28.6% | 100.0% | 100.0% | 365 | 28.9 / 98.7 |
| U2 | `antmicro_lvds_adapter` | `reserve` | 126/132 | 18.6% | 0 | 16.09 | 100.0 | 14.4% | 98.3% | 100.0% | 1586 | 102.2 / 264.9 |
| U2 | `daniestevez_adf4158` | `baseline` | 15/29 | 94.8% | 0 | 83.78 | 77.2 | 15.6% | 100.0% | 100.0% | 470 | 43.5 / 277.7 |
| U2 | `dangerousprototypes_buspirate6` | `blocks` | 63/153 | 41.1% | 0 | 33.19 | 52.11 | 4.0% | 100.0% | 100.0% | 3362 | 184.3 / 766.2 |
| U2 | `hugoyhu_sl21a_hub` | `blocks_s2` | 1/13 | 96.3% | 0 | 69.78 | 25.89 | 14.3% | 100.0% | 87.5% | 340 | 13.7 / 1047.3 |
| RP2040 | `rp2040_mini_sdr` | `combined` | 28/28 | 96.2% | 0 | 83.51 | 48.12 | 0.0% | 100.0% | 95.0% | 452 | 25.5 / 286.3 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | PASS | 84.56 | 110 | 38 | 0/7 (0%) |
| U1 | `ch32v305_uac2_dac` | PASS | 86.64 | 48 | 10 | 0/5 (0%) |
| U1 | `adum3165_usb_isolator` | PASS | 89.54 | 26 | 3 | 0/3 (0%) |
| U1 | `antmicro_usbc_pd` | PASS | 84.39 | 26 | 14 | 0/3 (0%) |
| U1 | `electroniccats_catsniffer` | PASS | 84.95 | 89 | 14 | 3/7 (43%) |
| U1 | `cardio_ecg_frontend` | PASS | 88.35 | 31 | 8 | 0/1 (0%) |
| U2 | `antmicro_lvds_adapter` | PASS | 89.92 | 152 | 17 | 0/6 (0%) |
| U2 | `daniestevez_adf4158` | PASS | 91.18 | 17 | 5 | 0/3 (0%) |
| U2 | `dangerousprototypes_buspirate6` | PASS | 85.18 | 859 | 12 | 1/27 (4%) |
| U2 | `hugoyhu_sl21a_hub` | PASS | 79.22 | 30 | 2 | 0/1 (0%) |
| RP2040 | `rp2040_mini_sdr` | PASS | 90.07 | 11 | 0 | 1/3 (33%) |

## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)

| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |
| :--- | :---: | :---: | :---: |
| `two_layer_return_gap` | 18 (0c / 18w) | 3 (0c / 3w) | +15 (+0c) |
| `fb_near_sw` | 2 (2c / 0w) | 1 (1c / 0w) | +1 (+1c) |
| `fb_under_inductor` | 2 (2c / 0w) | 1 (1c / 0w) | +1 (+1c) |
| `reference_split_crossing` | 5 (5c / 0w) | 4 (4c / 0w) | +1 (+1c) |
| `signal_under_crystal` | 1 (1c / 0w) | 0 (0c / 0w) | +1 (+1c) |
| `return_via` | 16 (0c / 16w) | 10 (0c / 10w) | +6 (+0c) |
| `two_layer_gnd_fragmented` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `mounting_hole_copper_clearance` | 8 (8c / 0w) | 8 (8c / 0w) | +0 (+0c) |
| `thermal_pad_via_paste_wicking` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `ground_tie_missing` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `switch_node_inner_or_oversized` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `reference_change_stitch_cap` | 7 (0c / 7w) | 12 (0c / 12w) | -5 (+0c) |
| `esd_to_connector` | 3 (0c / 3w) | 8 (0c / 8w) | -5 (+0c) |
| `decap_loop` | 3 (0c / 3w) | 15 (5c / 10w) | -12 (-5c) |
