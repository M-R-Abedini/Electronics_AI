# Wave 1 Benchmark Run: `u1_expert_w2base` (`git @ 32ff747`)

- **Suite:** `u1` (6 boards) | **Router timeout:** `120s` | **SA flags:** `None`
- **U1+U2 Summary:** mean coverage = `None%`, median coverage = `None%`, EAI median `lint_raw` = `None` vs Human median = `70.54`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | `baseline` | 0/133 | n/a | None | None | None | 25.4% | 98.3% | 90.0% | 1592 | 88.4 / 0.0 |
| U1 | `ch32v305_uac2_dac` | `baseline` | 0/56 | n/a | None | None | None | 15.2% | 100.0% | 96.4% | 738 | 68.4 / 0.0 |
| U1 | `adum3165_usb_isolator` | `baseline` | 10/24 | n/a | None | None | None | 6.8% | 96.3% | 100.0% | 432 | 35.8 / 0.0 |
| U1 | `antmicro_usbc_pd` | `baseline` | 8/41 | n/a | None | None | None | 26.9% | 94.3% | 100.0% | 425 | 52.5 / 0.0 |
| U1 | `electroniccats_catsniffer` | `baseline` | 18/103 | n/a | None | None | None | 9.3% | 100.0% | 95.1% | 1044 | 46.0 / 0.0 |
| U1 | `cardio_ecg_frontend` | `rigid` | 1/28 | n/a | None | None | None | 28.6% | 100.0% | 100.0% | 365 | 27.7 / 0.0 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | PASS | 85.82 | 110 | 38 | 0/7 (0%) |
| U1 | `ch32v305_uac2_dac` | PASS | 86.4 | 48 | 10 | 0/5 (0%) |
| U1 | `adum3165_usb_isolator` | PASS | 90.45 | 26 | 3 | 0/3 (0%) |
| U1 | `antmicro_usbc_pd` | PASS | 87.8 | 26 | 14 | 0/3 (0%) |
| U1 | `electroniccats_catsniffer` | PASS | 87.64 | 89 | 14 | 3/7 (43%) |
| U1 | `cardio_ecg_frontend` | PASS | 88.42 | 31 | 8 | 0/1 (0%) |

## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)

| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |
| :--- | :---: | :---: | :---: |
| `thermal_pad_via_paste_wicking` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `ground_tie_missing` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `switch_node_inner_or_oversized` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `return_via` | 0 (0c / 0w) | 2 (0c / 2w) | -2 (+0c) |
| `esd_to_connector` | 0 (0c / 0w) | 8 (0c / 8w) | -8 (+0c) |
| `reference_change_stitch_cap` | 0 (0c / 0w) | 12 (0c / 12w) | -12 (+0c) |
| `decap_loop` | 0 (0c / 0w) | 5 (1c / 4w) | -5 (-1c) |
| `mounting_hole_copper_clearance` | 0 (0c / 0w) | 2 (2c / 0w) | -2 (-2c) |
| `reference_split_crossing` | 0 (0c / 0w) | 4 (4c / 0w) | -4 (-4c) |
