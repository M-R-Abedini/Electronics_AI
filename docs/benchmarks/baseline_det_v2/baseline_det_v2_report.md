# Wave 1 Benchmark Run: `baseline_det_v2` (`git @ 44150dc`)

- **Suite:** `u1_u2_rp2040` (12 boards) | **Router timeout:** `600s` | **Max passes:** `5` | **Route workers:** `3` | **SA flags:** `None`
- **Time-limited (non-deterministic) routes:** `['antmicro_lvds_adapter', 'ch32v305_uac2_dac', 'dangerousprototypes_buspirate6']` | **Sanitize via wipeouts:** `[]`
- **U1+U2 Summary:** mean coverage = `78.48%`, median coverage = `78.62%`, EAI median `lint_raw` = `46.56` vs Human median = `65.67`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | Passes / Stop | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | `blocks` | 0/133 | 54.4% | 5 / pass_limit | 0 | 41.76 | 36.73 | 24.9% | 96.5% | 89.5% | 1210 | 70.6 / 524.3 |
| U1 | `ch32v305_uac2_dac` | `baseline` | 0/56 | 70.4% | 1 / timeout | 0 | 57.42 | 81.69 | 15.2% | 100.0% | 96.4% | 738 | 68.2 / 382.6 |
| U1 | `adum3165_usb_isolator` | `baseline` | 10/24 | 92.6% | 5 / pass_limit | 1 | 70.22 | 46.0 | 6.8% | 96.3% | 100.0% | 432 | 38.4 / 382.3 |
| U1 | `antmicro_usbc_pd` | `baseline` | 8/41 | 86.2% | 5 / pass_limit | 2 | 56.41 | 27.95 | 26.9% | 94.3% | 100.0% | 425 | 61.8 / 600.0 |
| U1 | `electroniccats_catsniffer` | `baseline` | 18/103 | 76.6% | 5 / pass_limit | 1 | 56.03 | 47.13 | 9.3% | 100.0% | 95.1% | 1044 | 50.0 / 675.0 |
| U1 | `cardio_ecg_frontend` | `baseline` | 0/28 | 61.9% | 5 / pass_limit | 0 | 52.5 | 89.06 | 3.6% | 88.2% | 100.0% | 338 | 31.9 / 90.1 |
| U2 | `antmicro_lvds_adapter` | `baseline_s2` | 69/132 | 80.6% | 4 / timeout | 0 | 65.37 | 34.57 | 15.2% | 100.0% | 100.0% | 1451 | 97.5 / 1471.7 |
| U2 | `daniestevez_adf4158` | `aprons` | 6/29 | 95.9% | 5 / pass_limit | 0 | 89.19 | 98.08 | 3.1% | 96.7% | 100.0% | 437 | 51.0 / 272.3 |
| U2 | `dangerousprototypes_buspirate6` | `blocks` | 63/153 | 70.0% | 1 / timeout | 0 | 56.67 | 52.11 | 3.6% | 100.0% | 100.0% | 3362 | 224.7 / 1397.3 |
| U2 | `hugoyhu_sl21a_hub` | `blocks_s2` | 1/13 | 96.3% | 5 / pass_limit | 0 | 70.03 | 28.76 | 14.3% | 100.0% | 87.5% | 340 | 13.3 / 850.7 |
| RP2040 | `rp2040_mini_sdr` | `combined` | 28/28 | 96.2% | 5 / pass_limit | 0 | 87.08 | 90.18 | 0.0% | 100.0% | 95.0% | 452 | 27.1 / 168.5 |
| GF | `greenfield_40p` | `combined` | 26/26 | 95.5% | 5 / pass_limit | 0 | 82.12 | 76.04 | 0.0% | 100.0% | 92.3% | 1174 | 27.3 / 135.1 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | PASS | 82.29 | 107 | 41 | 0/7 (0%) |
| U1 | `ch32v305_uac2_dac` | PASS | 86.09 | 48 | 10 | 0/5 (0%) |
| U1 | `adum3165_usb_isolator` | PASS | 87.49 | 26 | 3 | 0/3 (0%) |
| U1 | `antmicro_usbc_pd` | PASS | 83.81 | 26 | 14 | 0/3 (0%) |
| U1 | `electroniccats_catsniffer` | PASS | 84.94 | 89 | 14 | 3/7 (43%) |
| U1 | `cardio_ecg_frontend` | PASS | 88.42 | 29 | 1 | 0/1 (0%) |
| U2 | `antmicro_lvds_adapter` | PASS | 85.69 | 143 | 18 | 0/6 (0%) |
| U2 | `daniestevez_adf4158` | PASS | 94.72 | 15 | 1 | 0/3 (0%) |
| U2 | `dangerousprototypes_buspirate6` | PASS | 85.32 | 858 | 11 | 1/27 (4%) |
| U2 | `hugoyhu_sl21a_hub` | PASS | 79.41 | 30 | 2 | 0/1 (0%) |
| RP2040 | `rp2040_mini_sdr` | PASS | 92.87 | 11 | 0 | 1/3 (33%) |
| GF | `greenfield_40p` | PASS | 89.41 | 32 | 0 | 0/2 (0%) |

## `lint_raw` Rule Decomposition (EAI vs Human Expert on U1+U2)

| Lint Rule | EAI Total (Crit / Warn) | Human Total (Crit / Warn) | Gap (EAI - Human) |
| :--- | :---: | :---: | :---: |
| `reference_split_crossing` | 13 (13c / 0w) | 4 (4c / 0w) | +9 (+9c) |
| `fb_under_inductor` | 2 (2c / 0w) | 1 (1c / 0w) | +1 (+1c) |
| `signal_under_crystal` | 1 (1c / 0w) | 0 (0c / 0w) | +1 (+1c) |
| `two_layer_return_gap` | 13 (0c / 13w) | 3 (0c / 3w) | +10 (+0c) |
| `return_via` | 13 (0c / 13w) | 10 (0c / 10w) | +3 (+0c) |
| `fb_near_sw` | 2 (1c / 1w) | 1 (1c / 0w) | +1 (+0c) |
| `two_layer_gnd_fragmented` | 1 (0c / 1w) | 0 (0c / 0w) | +1 (+0c) |
| `mounting_hole_copper_clearance` | 8 (8c / 0w) | 8 (8c / 0w) | +0 (+0c) |
| `thermal_pad_via_paste_wicking` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `ground_tie_missing` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `switch_node_inner_or_oversized` | 0 (0c / 0w) | 1 (0c / 1w) | -1 (+0c) |
| `reference_change_stitch_cap` | 10 (0c / 10w) | 12 (0c / 12w) | -2 (+0c) |
| `esd_to_connector` | 4 (0c / 4w) | 8 (0c / 8w) | -4 (+0c) |
| `decap_loop` | 5 (0c / 5w) | 15 (5c / 10w) | -10 (-5c) |

## Edge Proximity & Compactness (EAI vs Human Expert, same outline)

Courtyard = gap between a part's courtyard and the outline; centre = distance of the part origin. Movable, not-edge-by-design parts only (connectors, holes, test points excluded).

| Split | Board | IC min gap (cy) E / X | IC median (centre) E / X | Parts <3 mm E / X | Outer quarter E / X | Hull/board E / X | NN median mm E / X | Side util |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U1 | `glasgow_fpga` | 2.22 / 5.66 | 19.65 / 15.00 | 6% / 0% | 8% / 1% | 0.53 / 0.52 | 2.00 / 2.00 | 0.3321 |
| U1 | `ch32v305_uac2_dac` | 2.56 / 3.56 | 7.86 / 8.96 | 36% / 32% | 18% / 13% | 0.64 / 0.68 | 2.09 / 1.62 | 0.6735 |
| U1 | `adum3165_usb_isolator` | 3.53 / 3.00 | 10.40 / 6.85 | 17% / 9% | 20% / 20% | 0.50 / 0.50 | 1.73 / 1.67 | 0.5241 |
| U1 | `antmicro_usbc_pd` | 2.32 / 1.57 | 4.84 / 5.37 | 56% / 56% | 34% / 30% | 0.95 / 0.89 | 1.57 / 1.22 | 0.644 |
| U1 | `electroniccats_catsniffer` | 0.10 / 2.79 | 7.00 / 9.32 | 27% / 35% | 10% / 20% | 0.75 / 0.78 | 1.93 / 1.73 | 0.4836 |
| U1 | `cardio_ecg_frontend` | 7.27 / 7.28 | 9.87 / 9.88 | 47% / 53% | 15% / 30% | 0.84 / 0.83 | 1.94 / 1.70 | 0.5007 |
| U2 | `antmicro_lvds_adapter` | 1.33 / 1.35 | 7.91 / 5.65 | 13% / 28% | 21% / 44% | 0.71 / 0.87 | 1.54 / 1.33 | 0.3371 |
| U2 | `daniestevez_adf4158` | 1.27 / 5.20 | 5.50 / 11.26 | 19% / 8% | 12% / 3% | 0.56 / 0.59 | 1.64 / 1.81 | 0.4949 |
| U2 | `dangerousprototypes_buspirate6` | 0.88 / 3.43 | 13.30 / 10.90 | 16% / 20% | 28% / 39% | 0.80 / 0.85 | 1.96 / 2.08 | 0.5233 |
| U2 | `hugoyhu_sl21a_hub` | 8.90 / 3.07 | 13.19 / 7.37 | 12% / 20% | 4% / 12% | 0.42 / 0.48 | 2.89 / 2.03 | 0.5281 |
| RP2040 | `rp2040_mini_sdr` | 0.95 / 1.35 | 5.80 / 6.00 | 29% / 29% | 6% / 6% | 0.71 / 0.70 | 2.22 / 2.73 | 0.6543 |
| GF | `greenfield_40p` | 8.28 / 4.86 | 13.35 / 20.16 | 8% / 0% | 42% / 47% | 0.27 / 0.71 | 2.45 / 20.32 | 0.0292 |

## Interfaces on the Saved Board (per pair and per supply domain)

| Split | Board | Pairs connected E / X | Open pairs (engine) | Open pairs (expert placement) | Open supply pads (engine) | Open supply pads (expert placement) |
| :---: | :--- | :---: | :--- | :--- | :--- | :--- |
| U1 | `glasgow_fpga` | 1/1 / 0/1 | - | /USB_P//USB_N | {'+1V2': 4, '+3V3': 44, '+5V': 4, 'GND': 57} | {'+3V3': 40, 'GND': 38} |
| U1 | `ch32v305_uac2_dac` | 0/1 / 1/1 | /D+//D- | - | {'+3.3V': 3, '+3.3VA': 1, '+5V': 1, '+5VA': 1, '-5V': 0, '-5VA': 3, '/Vref': 1, 'GND': 22} | {'+3.3V': 2, '+3.3VA': 0, '+5V': 8, '+5VA': 1, '-5V': 0, '-5VA': 2, '/Vref': 5, 'GND': 15} |
| U1 | `adum3165_usb_isolator` | 9/10 / 10/10 | /DD+//DD- | - | {'GND2': 5, 'VBUS2': 4} | {'GND2': 0, 'VBUS1': 0} |
| U1 | `antmicro_usbc_pd` | 0/0 / 0/0 | - | - | {'+12V': 0, '+5V': 3, 'GND': 2, 'VBUS': 0, 'VCC': 2} | {'GND': 1, 'VBUS': 1} |
| U1 | `electroniccats_catsniffer` | 1/5 / 5/5 | /2_4_GHZ_RF_P//2_4_GHZ_RF_N, /D+//D-, /RFI_P//RFI_N, /SUB_1_GHZ_RF_P//SUB_1_GHZ_RF_N | - | {'+3V3': 1, '/VDDR': 2, '/VDDS': 2} | {'+1V2': 1, '+3V3': 3, '/VDDR': 0, '/VDDS': 0, 'GND': 2} |
| U1 | `cardio_ecg_frontend` | 0/0 / 0/0 | - | - | {'+3.3V': 1, '+BATT': 3, 'GND': 2, 'GNDA': 2} | {'+3.3V': 1, '+BATT': 4, 'GND': 1, 'GNDA': 2} |
| U2 | `antmicro_lvds_adapter` | 4/10 / 9/10 | /Antmicro CM4 Baseboard DSI Connector /DSI.CLK_P//Antmicro CM4 Baseboard DSI Connector /DSI.CLK_N, /Antmicro CM4 Baseboard DSI Connector /DSI.D0_P//Antmicro CM4 Baseboard DSI Connector /DSI.D0_N, /Antmicro CM4 Baseboard DSI Connector /DSI.D1_P//Antmicro CM4 Baseboard DSI Connector /DSI.D1_N, /Antmicro CM4 Baseboard DSI Connector /DSI.D2_P//Antmicro CM4 Baseboard DSI Connector /DSI.D2_N, /Antmicro CM4 Baseboard DSI Connector /DSI.D3_P//Antmicro CM4 Baseboard DSI Connector /DSI.D3_N, /DSI to LVDS/LVDS.D1_P//DSI to LVDS/LVDS.D1_N | /DSI to LVDS/LVDS.D3_P//DSI to LVDS/LVDS.D3_N | {'+10V5': 2, '+1V8': 5, '+3V3': 1, '+5V': 4, 'GND': 15} | {'+VLED': 1, 'GND': 9} |
| U2 | `daniestevez_adf4158` | 0/0 / 0/0 | - | - | {'GND': 1} | - |
| U2 | `dangerousprototypes_buspirate6` | 0/2 / 1/2 | USB_D+/USB_D-, USB_P/USB_N | USB_P/USB_N | {'+1V1': 0, '+3V3': 1, '+VUSB': 7, 'GND': 2, 'VREF_VOUT': 6, 'VREG_ADJ': 1, 'VREG_ADJ_MCU': 1, 'VREG_EN': 2, 'VREG_OUT': 1, 'VREG_VIN': 2} | {'+1V1': 0, '+3V3': 1, '+VUSB': 7, 'GND': 0, 'VREF_VOUT': 2, 'VREG_ADJ': 1, 'VREG_ADJ_MCU': 1, 'VREG_EN': 0, 'VREG_OUT': 0} |
| U2 | `hugoyhu_sl21a_hub` | 5/5 / 5/5 | - | - | {'/VBUS': 1} | - |
| RP2040 | `rp2040_mini_sdr` | 1/1 / 1/1 | - | - | {'3v3': 0, 'GND': 1} | {'GND': 1} |
| GF | `greenfield_40p` | 1/1 / n/a/n/a | - | - | {'GND': 0} | - |

- ICs closer to the edge than the expert's (courtyard gap): **8/11** boards.

## Score Health (does the placement score agree with routed coverage?)

| Signal | Cross-board Spearman r (n) | Paired with expert: agreement (n) |
| :--- | :---: | :---: |
| pro_score_v2 | 0.1636 (11) | 0.0 (11) |
| selector placement_pro_score | 0.2818 (11) | 0.0 (11) |
| selector pf_rcost (lower = better) | -0.6727 (11) | 0.3636 (11) |
| component `chain_monotonicity` | None (0) | |
| component `critical_loops` | -0.3303 (11) | |
| component `escape_fronts` | 0.2727 (11) | |
| component `lint` | -0.0455 (11) | |
| component `pin_polarity` | -0.1537 (11) | |
| component `ratsnest` | 0.5909 (11) | |
| component `regularity` | 0.3909 (11) | |
| component `routability` | 0.808 (11) | |
| component `symmetry` | None (0) | |
| component `via_gap` | 0.578 (11) | |

- cross_board mixes board difficulty into coverage; paired (engine vs expert on the SAME board and router) does not. Decision rule (plan, Phase 3): keep the score only if it agrees with routing.
