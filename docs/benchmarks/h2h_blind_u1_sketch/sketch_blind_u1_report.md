# Phase 0 Blind Routing Head-to-Head: Backplane_KiCad 10.99 SketchRoute vs Electronics_AI (`blind_u1`)

- **Generated (UTC):** 2026-12-02T21:49:13+00:00
- **Grading Authority:** Stock KiCad `10.0.8` DRC (`delta_drc` after zone refill) & `eval/lint.py`.

## Track B1 — Partial Signal Routing (Up to 15 Stripped 2-Pin Signal Nets, Locked Expert Copper)

| Board | Nets | Engine | KiCad 10 Unrouted | B1 Coverage | Vias | Router DRC | Time |
| :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| `glasgow_fpga` | 15 | Backplane SketchRoute | 1 | 93.3% | 4 | 162 | 0.61s |
| `ch32v305_uac2_dac` | 15 | Backplane SketchRoute | 5 | 72.2% | 8 | 0 | 0.37s |
| `adum3165_usb_isolator` | 15 | Backplane SketchRoute | 0 | 100.0% | 9 | 0 | 0.28s |
| `antmicro_usbc_pd` | 15 | Backplane SketchRoute | 0 | 100.0% | 0 | 0 | 0.12s |
| `electroniccats_catsniffer` | 15 | Backplane SketchRoute | 3 | 80.0% | 23 | 11 | 13.6s |
| `cardio_ecg_frontend` | 15 | Backplane SketchRoute | 2 | 86.7% | 7 | 1 | 0.95s |

## Track B2 — Full-Board Routing on Untouched Expert Placement (Backplane SketchRoute Graded on KiCad 10.0.8)

| Board | FPs/L | Sketch Routed | KiCad 10 Unrouted | KiCad 10 Cov | Vias | Length (mm) | Router DRC | DRC Types | Lint Raw | Time (s) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: | :---: |
| `glasgow_fpga` | 118/4L | 308/338 | 26/307 | 91.5% | 248 | 2605.19 | **199** | `items_not_allowed:199` | 56.09 | 51.03s |
| `ch32v305_uac2_dac` | 98/2L | 216/216 | 0/210 | 100.0% | 98 | 1026.17 | **0** | `none` | 58.7 | 2.47s |
| `adum3165_usb_isolator` | 64/4L | 171/175 | 0/76 | 100.0% | 76 | 669.86 | **0** | `none` | 13.16 | 1.33s |
| `antmicro_usbc_pd` | 124/4L | 260/260 | 0/166 | 100.0% | 86 | 721.98 | **0** | `none` | 23.92 | 4.89s |
| `electroniccats_catsniffer` | 100/4L | 231/248 | 15/180 | 91.7% | 172 | 1551.06 | **0** | `starved_thermal:5` | 56.9 | 60.03s |
| `cardio_ecg_frontend` | 61/2L | 85/105 | 20/80 | 75.0% | 21 | 353.77 | **0** | `none` | 89.84 | 5.04s |
