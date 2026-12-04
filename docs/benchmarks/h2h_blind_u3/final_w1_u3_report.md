# Wave 1 Benchmark Run: `final_w1_u3` (`git @ ac0838c`)

- **Suite:** `u3` (3 boards) | **Router timeout:** `120s` | **SA flags:** `None`
- **U1+U2 Summary:** mean coverage = `None%`, median coverage = `None%`, EAI median `lint_raw` = `None` vs Human median = `None`

## Per-Board Routed Results

| Split | Board | Variant | Exits | Coverage | DRC New | `routed_quality_v2` | `lint_raw` | Blk Front | Via Pass | Pol Pass | HPWL (mm) | Place/Route (s) |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| U3 | `granit_audio` | `baseline` | 37/41 | 70.4% | 10 | 29.34 | 47.94 | 0.0% | 97.8% | 100.0% | 1573 | 107.9 / 194.9 |
| U3 | `olimex_esp32_poe_m2` | `baseline` | 26/62 | 67.4% | 1 | 43.49 | 21.58 | 15.2% | 85.7% | 100.0% | 2720 | 208.1 / 451.7 |
| U3 | `libresolar_mppt_2420_lc` | `combined` | 44/56 | 67.6% | 0 | 51.66 | 8.31 | 0.8% | 97.8% | 100.0% | 3922 | 113.8 / 170.2 |

## Pre-Route Placement Metrics (Strictly Separated from Routed Quality)

| Split | Board | Legal | `pro_score_v2` (pre-route) | Crossings | Polish Fronts | IC Edge Crowd |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| U3 | `granit_audio` | PASS | 87.41 | 93 | 0 | 0/2 (0%) |
| U3 | `olimex_esp32_poe_m2` | PASS | 78.05 | 617 | 27 | 0/8 (0%) |
| U3 | `libresolar_mppt_2420_lc` | PASS | 82.17 | 422 | 1 | 0/8 (0%) |
