# Phase 1A + 1B Final Sealed Holdout Validation (`Set U2`)

- **Sealed Corpus Integrity:** 5/5 SHA-256 verified before unlock
- **Calibration (`n=8` routed arms):** `r(ProV1, cov)=-0.4714`, `r(ProV2, cov)=-0.3823`, `r(ProV1, lint)=0.9564`, `r(ProV2, lint)=0.8838`

| Board | Legal (P0 -> P1) | Pro v1 (P0 -> P1) | Pro v2 (P0 -> P1) | HPWL (P0 -> P1) | Backwards Pol (P0 -> P1) | Via Gap Fail (P0 -> P1) | Blocked Fronts (P0 -> P1 / Exp) | Route Cov (P0 -> P1) | Lint Raw (P0 -> P1) | DRC New (P0 -> P1) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `antmicro_lvds_adapter` | PASS -> PASS | 86.35 -> 86.6 | 87.14 -> 89.36 | 1509 -> 1483 | 4/36 -> 0/34 | 2/59 -> 3/59 | 15 -> 17/118 (exp 0) | 19.9% -> 20.2% | 86.5 -> 100.0 | 3 -> 0 |
| `daniestevez_adf4158` | PASS -> PASS | 95.13 -> 94.6 | 91.85 -> 96.71 | 420 -> 402 | 3/21 -> 0/21 | 0/30 -> 0/30 | 7 -> 1/32 (exp 4) | 63.7% -> 58.1% | 100.0 -> 100.0 | 138 -> 178 |
| `dangerousprototypes_buspirate6` | PASS -> PASS | 79.5 -> 75.54 | 84.02 -> 84.77 | 3476 -> 4147 | 9/52 -> 1/54 | 3/92 -> 2/92 | 26 -> 10/304 (exp 2) | 41.6% -> 41.8% | 47.3 -> 34.4 | 0 -> 0 |
| `hugoyhu_sl21a_hub` | PASS -> PASS | 71.82 -> 70.98 | 81.95 -> 80.77 | 291 -> 323 | 0/7 -> 1/8 | 0/14 -> 0/14 | 1 -> 0/14 (exp 0) | 99.1% -> 100.0% | 10.0 -> 17.9 | 0 -> 0 |
