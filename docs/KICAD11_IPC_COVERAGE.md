# KiCad 11 IPC API: coverage of the placer's SWIG dependency

Status: measurement, 2026-12-05. Nothing in the production engine path or the KiCad 10.0.8 pin
(`eda-agent/src/eda_agent/placer/toolchain.py`) changes with this document.

Question: how much of what `eda-agent/src/eda_agent/placer/io/kicad_pcbnew_helper.py` does through
SWIG `pcbnew` can the KiCad 11 IPC API (headless `kicad-cli api-server`, protobuf over NNG) do, and
what is left to build before the engine can move off KiCad 10?

## Summary

1. **The DSN/SES claim holds in upstream KiCad, but the API is new and not frozen yet.**
   Upstream master has `RunBoardJobExportSpecctraDsn` and `ImportSpecctraSession`. Both came in
   with commit `e6e8b6bf5f` "API: Support specctra import/export" (2026-10-15), which also added
   QA tests in `qa/tests/api/test_api_jobs.cpp`. Both are marked `Since: 11.0`. The Windows nightly
   `10.99.0.7240.g27bc615206` (2026-12-05) has them in `bin/kiapi.dll`. Master also has a
   `kicad-cli pcb export specctra` command, which 10.0.8 does not have.
2. **Moving to 11 is not optional.** SWIG, wxPython and the Python integration were removed from
   master in `65a442b1d2` (2026-03-22, "REMOVED: SWIG, wxPython, and Python integration"). The
   top-level and `pcbnew` `CMakeLists.txt` files no longer mention SWIG. The extracted nightly
   has no `pcbnew.py`, no `_pcbnew.pyd` and no `python.exe`. Nothing in the helper can run on
   KiCad 11, so every subcommand needs an IPC version.
3. **Coverage (sources read, then a live probe on two board copies; see "Probe status"):**

   | Status | Operations | What it means |
   |---|---:|---|
   | covered | 47 | one IPC call (or a short sequence) does the same thing |
   | partial | 17 | possible, but needs new client-side code (mostly geometry) or is too slow as one call per item |
   | unverified | 5 | the RPC exists, but its behaviour on our flow needs a live probe |
   | missing | 7 | no IPC equivalent; must be computed client-side or dropped |

   The per-operation detail is in the coverage matrix below.

   **Every file, item and Specctra operation is covered.** The live probe ran load, footprint
   move, flip, DSN export, SES import, refill, DRC and save on the 10.99 nightly. Covered also
   includes rotate, creating tracks, vias, zones and rule areas with our own UUIDs, refill,
   design rules, net classes, DSN export and SES import.
   **None of the geometry is covered.** The API has no `TransformShapeToPolygon` with clearance,
   no polygon booleans or inflate, no board-outline polygon with holes, no courtyard cache, no
   `HitTestFilledArea` and no unconnected-count call. These back the obstacle export, the ECO
   routing strip, the dangling prune, the courtyard derivation, the silkscreen cleanup and every
   unrouted-count report.
4. **Blockers and risks:**
   - **B1. The DSN job exports a stale board. Confirmed by the probe.** The headless job handler
     loads the board from disk once and caches it for the life of the server process
     (`pcbnew_jobs_handler.cpp:665-680`). On both probe boards, the DSN exported after moving a
     footprint was byte-identical to the baseline, apart from its header path. That held both
     before and after `SaveDocument`, although the saved file had the move. `kicad-cli pcb
     export specctra` on the saved file did see it (2.8-4.7 s per export). Our `prepare` edits
     the board and then exports it, so the backend must save, then export with the CLI command
     or a fresh server, every time. One `route_check` runs
     `prepare` twice (`route/check.py`, the re-route pass on the locked board), so a shared
     server would hand Freerouting the first board again.
   - **B2. No connectivity API.** The 15 `_unconnected()` calls that feed the denominator and
     unrouted reports need a replacement. The probe shows that a `StartDrcTask` run works as
     one: it takes 0.3-0.5 s per board here and reports `DRCET_UNCONNECTED_ITEMS` markers
     (1 on `pic_programmer` after the probe's moves, 0 on `pico_evb` after the SES import).
     Its counts are not yet proven to match `GetUnconnectedCount` on 10.0.8, and the
     "tracks only" denominator still needs the zones out of the board first.
   - **B3. Geometry moves into our own process.** About 2,000 of the helper's 3,286 lines
     depend on KiCad's geometry kernel. They must be re-implemented with `shapely`, which pixi
     already ships. They then need a parity harness against KiCad 10.0.8 so the DSN keepouts and
     the silkscreen moves do not drift.
   - **B4. One Specctra workaround is still needed.** The "via drill equals the Default drill"
     bug that `_restore_via_drills` works around is still in master
     (`specctra_import.cpp:217`). Two other workarounds become obsolete: see "Specctra path".
   - **B5. The repo's existing `Kicad11IpcBackend` targets the Backplane fork, not upstream.**
     - It passes `--idle-exit` to `kicad-cli api-server`; upstream defines only
       `PROJECT_OR_FILE` and `--socket` (`command_api_server.cpp:58-67`). The nightly's
       `api-server --help` lists exactly those two.
     - It waits for the server's "listening at" line on a pipe. On Windows that line is block
       buffered, and the probe hung on it for 10 minutes before being switched to polling
       `GetVersion` (the server answers within 1.7-3.1 s).
     - It expects an `api.desc` in `share/kicad` or `share/backplane`, but upstream installs only
       `share/kicad/schemas` (`api/CMakeLists.txt:205-209`), and the nightly ships no `api.desc`.
     - It finds `kicad-cli` under `~/.electronics_ai/bench_tools/backplane_kicad`
       (`kicad11_ipc.py:152`, `:165`, `:308`).
     - Its Python SES importer (`ses_ipc_import.py`, 549 lines) is replaced by upstream
       `ImportSpecctraSession`.
   - **B6. 10.99 writes a new board format.** It saves `(version 20261031)`, and footprint
     poses move to a `(transform (translate …) (rotate …) (scale …))` block, where 10.0.8 writes
     `(version 20260206)` and `(at …)`. Every file the 11 backend saves is unreadable by KiCad
     10. Any of our own code that reads footprint poses from `.kicad_pcb` text must also learn the
     new form.
5. **Estimated size: about 5 to 8 engineer-weeks.** That covers the IPC backend, the
   client-side geometry layer, and a parity harness against 10.0.8 on the corpus. The
   breakdown is in "Migration size".
6. **When to start:** at the first KiCad 11.0 RC, once the `11.0` branch exists and the
   `kiapi` protos stop changing on it, and only after `scripts/kicad11_ipc_probe.py` passes on
   that RC. The geometry layer (B3) has no 11 dependency and can start now against 10.0.8; it
   is the largest and riskiest piece. See "Recommended trigger".

## Sources and versions

| What | Version | Where |
|---|---|---|
| Upstream source read for this doc | master `7062707e47727ebabd1532a4aefa0e3d46169975` (2026-12-05) | sparse clone of `gitlab.com/kicad/code/kicad` |
| Nightly build | `kicad-nightly-10.99.0.7240.g27bc615206-x86_64-lite.exe`, sha256 `1e2d1ffa…725270b` | `downloads.kicad.org/kicad/windows/explore/nightlies` |
| Nightly protos (probe descriptor) | `27bc615206bf647520f2c16410369c0288e36000` (2026-12-04) | `github.com/KiCad/kicad-source-mirror`, `api/proto` |
| Specctra API commit | `e6e8b6bf5f` (2026-10-15), 1,843 commits before the nightly | mirror history of `board_jobs.proto` and `specctra_import.cpp` |
| SWIG removal | `65a442b1d2` (2026-03-22), followed by `c8cc413d86` and `cf5794ed09` | commit search on the mirror |
| `kicad-python` (kipy) | PyPI 0.9.3 (2026-12-01); GitLab main `224f78a` | no Specctra wrapper yet; the IPC calls are made with raw protobuf |

Short names used in the tables. All paths are at master `7062707e`. Permalink form:
`https://gitlab.com/kicad/code/kicad/-/blob/7062707e47727ebabd1532a4aefa0e3d46169975/<path>#L<line>`.

| Short name | File |
|---|---|
| `BC` | `api/proto/board/board_commands.proto` |
| `BT` | `api/proto/board/board_types.proto` |
| `BJ` | `api/proto/board/board_jobs.proto` |
| `BR` | `api/proto/board/board_rules.proto` |
| `BK` | `api/proto/board/board_tasks.proto` |
| `B` | `api/proto/board/board.proto` |
| `EC` | `api/proto/common/commands/editor_commands.proto` |
| `PC` | `api/proto/common/commands/project_commands.proto` |
| `BA` | `api/proto/common/commands/base_commands.proto` |
| `H` | `pcbnew/api/api_handler_pcb.cpp` |
| `HB` | `pcbnew/api/api_handler_board.cpp` |
| `JH` | `pcbnew/pcbnew_jobs_handler.cpp` |
| `SI` | `pcbnew/specctra_import_export/specctra_import.cpp` |
| `SE` | `pcbnew/specctra_import_export/specctra_export.cpp` |
| `CLI` | `kicad/cli/command_api_server.cpp` |

## Probe status

- **Setup:**
  - Downloaded the official lite nightly (249 MB) and unpacked it with 7-Zip into a scratch
    folder, without running the installer. Nothing touched `C:\Program Files\KiCad\10.0`, the
    registry or file associations.
  - Ran the server with config, cache and temp redirected into the probe's work folder.
  - Checked the unpacked files: no `pcbnew.py`, no `_pcbnew.pyd`, no `python.exe` and no
    `api.desc`. `bin/kiapi.dll` carries both Specctra messages.
  - Built the descriptor set from the nightly's own `api/proto` (`protoc --include_imports`).
- **Live run** with `scripts/kicad11_ipc_probe.py` on nightly `10.99.0-7240-g27bc615206`
  (`GetVersion`). Each board was a copy: the nightly's own `pic_programmer` demo, and
  `pico_evb` from the corpus. All IPC steps passed on both.

  | Step | `pic_programmer` (63 footprints, 370 tracks) | `pico_evb` (107 footprints, 1,326 tracks, 200 vias, 260 zones) |
  |---|---|---|
  | Server ready (`GetVersion` answers) | 1.7 s | 3.1 s |
  | `UpdateItems` footprint +2 mm in a commit | ok; saved file has the move | ok; saved file has the move |
  | DSN job before save / after save | unchanged both times (B1) | unchanged both times (B1) |
  | `kicad-cli pcb export specctra` on the saved file | sees the move (`C1` 110490 → 112490) | sees the move (`FID3` 170000 → 172000) |
  | `FlipItems` `BFD_LEFT_RIGHT` | F.Cu → B.Cu | F.Cu → B.Cu |
  | Freerouting 2.5.0, 3 passes, on the CLI DSN | not run | hit the probe's 900 s limit; a 745 KB session was still written |
  | `ImportSpecctraSession` | – | ok in 0.24 s: tracks 1,326 → 1,399, vias 200 → 202, `skipped_count` 3, reported instead of aborting |
  | `RefillZones` | ok, 0.8 s | ok, 0.2 s |
  | `StartDrcTask` | 66 markers: 1 unconnected, 63 library-footprint issues (the lite build has no libraries), 1 PTH in courtyard, 1 copper outside the board | 308 markers: 0 unconnected, 2 dangling vias, 107 library-footprint issues, 199 silk line width |
  | `SaveCopyOfDocument` | ok | ok |

- **What the import did on `pico_evb`:**
  - It removed the 259 teardrop zones along with the routing it replaced, the same as our
    `finish` does on purpose.
  - The 1,435 `(type protect)` wires in the session came back with 90 items locked, although
    the original had no locked copper. Every protected item in a session comes back locked; the
    engine must account for that.
  - The imported board has no duplicate tracks or vias.
- **Not proven by the probe:**
  - The fixed-copper dedupe question, because `pico_evb` has no locked copper before routing.
  - The via-drill restore (B4), because no imported via had the Default drill.
  - Behaviour on a full Freerouting run that finishes normally.
  - The rows still marked unverified in the matrix (unfill, text inside a footprint container,
    moving fills with `center_on_sheet`, legacy upgrade).
- **To run it again** (on copies only; the script refuses a `KiCad\10.0` root):

  ```powershell
  ~\.electronics_ai\bench_tools\ipc_venv\Scripts\python.exe -I scripts\kicad11_ipc_probe.py --kicad-root <unpacked-nightly> --desc <api.desc> --board <board.kicad_pcb> --out probe_out --freerouting-jar D:\project\Electronics_AI\.runtime\tools\freerouting\freerouting-2.5.0.jar --java <pixi-env>\Library\bin\java.exe
  ```

  `.github/workflows/kicad11-ipc-probe.yml` does the same on a manual trigger, against the
  newest nightly and its bundled `pic_programmer` demo. It is non-blocking and has not been run
  in CI yet.

## Specctra path (every `route_check`)

| Helper behaviour on 10.0.8 | Upstream master | Consequence |
|---|---|---|
| `pcbnew.ExportSpecctraDSN(board, path)` exports the in-memory board after `prepare` strips routing and pour zones, restricts plane layers and clamps net-class vias (`kicad_pcbnew_helper.py:329-377`) | `RunBoardJobExportSpecctraDsn` (`BJ:485-490`, handler `H:2979-2993`). The job runs `DSN::ExportBoardToSpecctraFile` on `getBoard(m_filename)`. Headless, that is the file on disk, cached in `m_cliBoard` at the first job (`JH:665-680`, `JH:2073-2115`). The CLI has the same exporter as `kicad-cli pcb export specctra`. | **Covered, behaves differently (confirmed by the probe).** Make the edits, `SaveDocumentAs` the `out_board`, then export that file with `kicad-cli pcb export specctra` or a fresh server. The in-server job exported the unedited board even after a save (B1). |
| `prepare` drops placement-only rule areas before the export, because 10.0.8 writes every rule area as a full keepout (`kicad_pcbnew_helper.py:351-358`) | The exporter skips rule areas that allow both tracks and vias (`SE:920`, `SE:1380`) | **Workaround obsolete** on 11. Verify on the RC. |
| `pcbnew.ImportSpecctraSES(board, ses)` deletes every track, so `finish` keeps the locked copper out and re-adds it (`_reconcile_fixed`, lines 533-548, 574-581) | `ImportSpecctraSession` (`BC:334-354`, handler `H:2142-2186`) works inside the API commit. It removes only unlocked tracks and vias (`SI:353-359`). | **Covered, behaves differently.** Locked copper survives. The probe imported a `pico_evb` session cleanly (no duplicates; the board had no locked copper). Session wires of type `protect` come back locked. Whether the session echoes pre-existing fixed wiring is still open; if it does, `_reconcile_fixed` becomes a client-side dedupe through `DeleteItems`. |
| `_sanitize_ses_placement` removes `(place REF**_n)` entries so that an unknown reference does not abort the whole import (lines 468-500) | Unknown references, layers and padstacks are counted in `skipped_count` instead of aborting (`SI:366-387`, `BC:348-354`) | **Workaround obsolete.** The probe got `skipped_count` 3 and a one-line report on `pico_evb`, and the rest of the session imported. |
| `_restore_via_drills` puts back drills that the importer cleared when they equal the Default net class drill (lines 503-530) | Still there: `if( drill_diam_iu == aViaDrillDefault ) drill_diam_iu = UNDEFINED_DRILL_DIAMETER;` (`SI:217`) | **Still needed.** Port it with `GetItems(KOT_PCB_VIA)` plus `UpdateItems` on `PadStack.drill` (`BT:414`, `BT:444`). |
| `ZONE_FILLER(board).Fill(board.Zones())` after the import | `RefillZones`, synchronous in headless sessions (`BC:361-372`), or `StartRefillZonesTask` (`BK:36`) | **Covered** |

## Coverage matrix by subcommand

The status words are the ones defined in "Summary". The **Op** column is the SWIG operation the
helper uses, with its helper function. The **IPC equivalent** column gives the call and its
source line.

### File and session (used by all 16 subcommands)

| Op | IPC equivalent | Status |
|---|---|---|
| `pcbnew.LoadBoard(path)` (16 times) | `kicad-cli api-server <file>` preloads the board (`CLI:58-67`). `OpenDocument` (`PC:133`) and `GetOpenDocuments` (`EC:46`) give the document handle. | covered |
| `pcbnew.SaveBoard(path, board)` (16 times) | `SaveDocument` (`PC:164`). `SaveDocumentAs` and `SaveCopyOfDocument` (`EC:79`, `EC:97`). Headless save also writes the project (`headless_pcb_context.cpp:109-129`). | covered |
| Removed items kept alive by the SWIG ownership rule (`_KEEP_ALIVE`) | Not needed: items are referenced by KIID and removed with `DeleteItems` (`EC:303`) | covered (simpler) |
| `pcbnew.Version()` / `GetBuildVersion()` (`dump`) | `GetVersion` (`BA:27`) | covered |
| `board.GetFileFormatVersionAtLoad()` (`dump`) | none | missing (read the `(version …)` token from the file) |

### `prepare` (strip, keep planes, obstacles, DSN)

| Op | IPC equivalent | Status |
|---|---|---|
| `GetTracks`, `Zones`, `IsLocked`, `GetIsRuleArea`, `m_Uuid` | `GetItems` (`EC:242`) with `KOT_PCB_TRACE`, `ARC`, `VIA` and `ZONE`. `LockedState` is on every item. `Zone.type` includes `ZT_RULE_AREA` (`BT:1021`). | covered |
| `board.Remove` / `board.Add` (strip routing and pours, then put back fixed copper and planes) | `DeleteItems` and `CreateItems` inside `BeginCommit`/`EndCommit` (`EC:144-187`). An item created with an existing KIID keeps it (`HB:560-567`, `pcb_track.cpp:486`, `zone.cpp:416`). | covered |
| `_restrict_layers`: `zone.SetLayerSet(LSET)` | `UpdateItems` with `Zone.layers` (`BT:1021`) | covered |
| `_unconnected`: `BuildConnectivity` plus `GetUnconnectedCount` (the denominator) | No RPC. Substitutes: `StartDrcTask` and count `DrcMarker` unconnected entries (`BK:47-80`, `BR:221`), or `GetConnectedItems` (`BC:265`) plus a ratsnest computed client-side. | missing (B2) |
| `_clamp_illegal_netclass_vias`: `ds.m_MinThroughDrill`, `m_ViasMinSize`, `m_ViasMinAnnularWidth`; `nc.SetViaDrill` / `SetViaDiameter` | `GetBoardDesignRules` → `MinimumConstraints` (`BC:127`, `BR:28`). `GetNetClasses` / `SetNetClasses` with `via_stack` (`PC:28-42`, `project_settings.proto:44`). | covered |
| `_obstacles`: `TransformShapeToPolygon(poly, layer, clearance, maxError, ERROR_INSIDE/OUTSIDE)` for graphics, text and pads | Pads: `GetPadShapeAsPolygon` (`BC:380`), without clearance. Text: `GetTextAsShapes` (`BA:72`). Shapes: raw `BoardGraphicShape` (`BT:560`). Growing by clearance, `maxError`, and the booleans `BooleanIntersection` and `Inflate` have no RPC. | partial (B3) |
| `_obstacles`: `GetBoardPolygonOutlines` (Edge.Cuts with holes) plus `Inflate` by the copper-edge clearance | `GetBoardBoundingBox(BBBM_BOARD_EDGES_ONLY)` returns a box only (`BC:659`). The outline must be rebuilt client-side from Edge.Cuts shapes. | partial (B3) |
| `_obstacles`: `pad.GetLocalClearance`, `GetLocalSolderMaskMargin`, `GetAttribute`, `IsOnLayer` | `Pad.copper_clearance_override` (`BT:771`). `PadStack` solder-mask overrides (`BT:275`, `BT:367`). `PadType` (`BT:700`). `CheckPadstackPresenceOnLayers` (`BC:411`). | covered |
| `_signal_clearance`: `pad.GetOwnClearance(layer)` (rule-resolved) | Net-class clearance through `GetNetClassForNets` (`BC:282`). Custom-rule resolution is not exposed. | partial |
| `pcbnew.ExportSpecctraDSN` | `RunBoardJobExportSpecctraDsn` / `kicad-cli pcb export specctra` (see "Specctra path") | covered, reads from disk (B1) |
| Report fields: `GetCopperLayerCount`, `m_TrackMinWidth`, footprint and pad counts | `GetBoardEnabledLayers` (`BC:59`), `MinimumConstraints.min_track_width` (`BR:28`), `GetItems` | covered |

### `finish` (SES import, reconcile, refill, report)

| Op | IPC equivalent | Status |
|---|---|---|
| Strip routing and copper zones, drop stale teardrops (`IsTeardropArea`) | `GetItems` with `Zone.type == ZT_TEARDROP` (`BT:814`), then `DeleteItems` | covered |
| `pcbnew.ImportSpecctraSES` | `ImportSpecctraSession` (`BC:340`, `H:2142`) | covered, behaves differently (see "Specctra path") |
| `_reconcile_fixed` (`_signature` from position, width, drill, net, layers) | `GetItems` data is enough for the signature; then `DeleteItems` | partial (the dedupe rule depends on the probe) |
| `_restore_via_drills`: `via.SetDrill` | `UpdateItems` on `Via.pad_stack.drill` (`BT:520`, `BT:414`) | covered (still required) |
| `_routing_stats`: `GetLength`, `GetWidth`, classes | `Track` and `Arc` geometry (`BT:149`, `BT:176`); length computed client-side | covered |
| `_pad_rows`: `pad.HitTest(point, 0)` against track ends and vias | `HitTest` RPC (`EC:422`), one item and one point per call. Use client-side pad polygons from `GetPadShapeAsPolygon` for volume. | partial (performance) |
| `_refill_modified_zones`: `UnFill`, delete teardrops, `ZONE_FILLER.Fill` | `RefillZones` (`BC:366`). Unfill: `UpdateItems` with `Zone.filled=false`; `ZONE::Deserialize` reads fills only when `filled` is true (`zone.cpp:521-528`). | covered (fill); unverified (unfill) |
| `_unconnected` before and after the refill | see `prepare` | missing (B2) |

### Post-route surgery: `lock_routing`, `sanitize`, `prune_dangling_by_drc`, `inject_return_vias`

| Op | IPC equivalent | Status |
|---|---|---|
| `t.SetLocked(True)` on all tracks (`lock_routing`) | `UpdateItems` with `locked=LS_LOCKED` (`BT:155`, `BT:531`) | covered |
| Remove items by UUID, never locked ones (`sanitize`) | `GetItemsById` (`EC:252`), then `DeleteItems` | covered |
| Iterative dangling prune: `pad.HitTest`, `track.HitTest`, `via.GetLayerSet().CuStack()`, `zone.HitTestFilledArea(layer, pt)` | `HitTest` RPC per item and point (`EC:422`). Zone fill polygons come from `Zone.filled_polygons` (`BT:1042`). Thousands of tests per board: must be client-side geometry. | partial (B3) |
| `board.FindNet(name)` | `GetNets` (`BC:215`) | covered |
| New through via with `SetPosition`, `SetLayerPair`, `SetWidth`, `SetDrill`, `SetNet`, `SetLocked`, `SetIsFree`, `SetUuidDirect` (`inject_return_vias`) | `CreateItems` with `Via`: type, pad stack, net, `locked`, `is_free` (`BT:554`), and an `id` that is kept (`HB:560`, `pcb_track.cpp:657`) | covered |
| Placement test: `GetBoardPolygonOutlines`, `pad.HitTest(pt, clearance)`, rule area `GetDoNotAllowVias` plus `HitTest` | Outline: see `prepare` (partial). Keepout flags: `RuleAreaSettings.keepout_vias` (`BT:977`). Distance tests: client-side. | partial (B3) |

### `heal_thermals`, `heal_mask_bridges`

| Op | IPC equivalent | Status |
|---|---|---|
| `pad.SetThermalSpokeAngleDegrees(45)`, `SetThermalGap` | `PadStack` zone settings → `ThermalSpokeSettings{width, angle, gap}` (`BT:739`, `BT:268`), via `UpdateItems` | covered |
| `pad.SetLocalZoneConnection(ZONE_CONNECTION_FULL)` | `ZoneConnectionSettings.zone_connection` (`BT:268-273`) | covered |
| Mask apertures: `_graphic_sources` (board drawings, footprint graphics, fields) on F/B.Mask | `GetItems` for board shapes and text; footprint children through `FootprintInstance.definition.items` (`BT:1558`, `BT:1583`) | covered |
| `zone.HasFilledPolysForLayer`, `GetFilledPolysList`, overlap with the mask polygon, `BooleanSubtract(owner.Outline())`, `GetAssignedPriority`, `GetOutlineArea` | `Zone.filled_polygons`, `priority` and `outline` (`BT:1021-1046`); booleans and areas client-side | partial (B3) |
| New fill-only rule area with `SetIsRuleArea`, `SetDoNotAllow*`, outline, name and UUID | `CreateItems` with `Zone{type=ZT_RULE_AREA, rule_area_settings{keepout_copper,…}}` (`BT:977`, `BT:1021`) | covered |

### `dump` (Board IR read)

| Op | IPC equivalent | Status |
|---|---|---|
| Net classes: `GetEffectiveNetClass(name)` with clearance, track, via, diff pair and microvia sizes | `GetNetClassForNets` (`BC:282`), `NetClassBoardSettings` (`project_settings.proto:33-50`) | covered |
| Rules: `m_TrackMinWidth`, `m_MinClearance`, `m_ViasMinSize`, `m_MinThroughDrill`, annular, microvia, hole, edge and hole-to-hole clearances, silk, `GetBoardThickness` | `MinimumConstraints` fields 1-16 (`BR:28`); thickness from `GetBoardStackup` (`BC:40`) | covered |
| `ds.m_MaxError` (arc approximation) | none | missing (use the KiCad default, 0.005 mm, client-side) |
| Copper layers: `GetLayerName`, `GetStandardLayerName`, `GetEnabledLayers().CuStack()` | `GetBoardEnabledLayers`, `GetBoardLayerName` (`BC:59`, `BC:187`) | covered |
| `board.GetLayerType(layer)` (signal, power, mixed, jumper) | `BoardStackupLayerType` has copper and dielectric only (`B:85-93`) | missing |
| `_outline` (polygon with holes and area) | see `prepare` | partial (B3) |
| Footprints: ref, value, lib id, uuid, pose, side, lock, attributes, sheet name and path, description | `FootprintInstance` (`BT:1583-1638`), `FootprintAttributes` (`BT:1405`) | covered |
| `fp.GetCourtyard(F/B_CrtYd)` after `BuildCourtyardCaches` | Courtyard shapes are among the footprint definition items. Chaining them into a polygon is client-side. | partial (B3) |
| `_footprint_body_box`, `_footprint_silk_local_box` (`TransformShapeToPolygon`, `GetBoundingBox`) | `GetBoundingBox` RPC per item (`EC:346`); polygons client-side | partial |
| Pads: number, net, local pose, `GetFPRelativeOrientation`, size per layer, shape, kind, drill, pin function and type, uuid | `Pad` plus `PadStack` (`BT:758`, `BT:444`), `SymbolPinInfo` (`BT:778`) | covered |
| Custom pad outline (`PAD_SHAPE_CUSTOM`) | `GetPadShapeAsPolygon` (`BC:380`) | covered |
| Zones: priority, filled, filled area per layer, settings (clearance, min thickness, thermal, island mode, hatch), outline | `Zone`, `CopperZoneSettings` (`BT:939`, `BT:1021`); areas client-side | covered |
| `zone.IsIsland(layer, i)` (with `include_fill`) | `ZoneFilledPolygons` carries no island flag (`BT:1006`) | missing |
| Routing geometry (segments, arcs, vias, lock state) | `Track`, `Arc`, `Via` | covered |
| `_obstacles`, `_fixed_artwork`, `_extract_silkscreen_texts` | as in `prepare` and the silkscreen section | partial |
| `native_unconnected` | see `prepare` | missing (B2) |

### `place` (pose write, ECO routing strip, silkscreen)

| Op | IPC equivalent | Status |
|---|---|---|
| `fp.SetPosition`, `SetOrientationDegrees`, `SetLocked` | `UpdateItems` with `FootprintInstance.position`, `orientation` and `locked` (`BT:1583-1589`; `footprint.cpp:840-843`) | covered |
| `fp.Flip(pos, FLIP_DIRECTION_LEFT_RIGHT)` | `FlipItems{direction=BFD_LEFT_RIGHT}` (`BC:590-616`). The default is top-bottom, so pass the direction. Setting `FootprintInstance.layer` does **not** mirror the children (`footprint.cpp:843`). | covered |
| Strip modes 1/2/3/5 (all routing, plus zones, unlocked only) | `GetItems` + `DeleteItems` | covered |
| Strip mode 4: `_eco_strip_routing` (old and new pad polygons with clearance, track collision, iterative prune) | Pad polygons from `GetPadShapeAsPolygon`, grown client-side; prune as in `sanitize` | partial (B3) |
| `_invalidate_zone_fill`: `zone.UnFill()` | `UpdateItems` with `filled=false` | unverified |
| `fp.IsFlipped`, `GetPosition` comparisons | `FootprintInstance.layer` and `position` | covered |

### `macro_apply`

| Op | IPC equivalent | Status |
|---|---|---|
| Keep only some footprints; strip tracks and zones | `DeleteItems` | covered |
| Pose and flip | as in `place` | covered |
| `_add_copper`: `PCB_TRACK`/`PCB_ARC` (start, mid, end, width, layer, net, lock, UUID), `PCB_VIA` (type, layer pair, drill, filled and capped flags), copper `ZONE` (layers, net, outline, pad connection, name, priority), rule areas | `CreateItems` with `Track`, `Arc`, `Via` (`DrillProperties.capped` and `filled`, `BT:428-430`), `Zone` (`BT:1021`), with the UUIDs kept | covered |
| `_safe_delete_zone` (SWIG `Remove(ZONE)` crash workaround) | `DeleteItems` | covered (workaround obsolete) |

### `refill`, `filled_hits`

| Op | IPC equivalent | Status |
|---|---|---|
| `ZONE_FILLER.Fill` | `RefillZones` (`BC:366`) | covered |
| `zone.HitTestFilledArea(layer, pt, 0)` on five probe points per disc | `Zone.filled_polygons`, then point-in-polygon client-side | partial (easy) |

### `clean_silkscreen` (and `place --clean-silk`)

About 1,120 helper lines (1596-2722).

| Op | IPC equivalent | Status |
|---|---|---|
| Read reference and value fields and board text: `IsVisible`, `GetTextSize`, `GetTextThickness`, `GetTextAngleDegrees`, `IsMirrored`, `GetShownText`, layer, position | `Field{visible, text: BoardText}` (`BT:1384`, `BT:654`), `TextAttributes`. Shown text: `ExpandTextVariables` (`PC:93`). | covered |
| Write `SetVisible`, `SetTextSize`, `SetTextThickness`, `SetTextAngleDegrees`, `SetMirrored`, `SetPosition`, `SetLayer` | `UpdateItems` on the footprint fields or on the board text | covered |
| `_ensure_fab_reference`: new `PCB_TEXT` on F/B.Fab with UUID | `CreateItems` with `BoardText` in the footprint container (`EC:187`, `container`) | unverified (footprint as container) |
| `_try_add_leader_line`: new `PCB_SHAPE` segment | `CreateItems` with `BoardGraphicShape` (`BT:560`) | covered |
| `GetBoundingBox` of text and graphics (many per board) | `GetBoundingBox` RPC (`EC:346`) in batches; or glyph shapes from `GetTextAsShapes` (`BA:72`) | partial (performance) |
| Mask and copper clearance polygons, `_box_inside_outline` against `GetBoardPolygonOutlines` | client-side | partial (B3) |
| `GetDrillValue`, via positions for via-aware placement | `Via` | covered |

### `center_on_sheet`

| Op | IPC equivalent | Status |
|---|---|---|
| `GetBoardEdgesBoundingBox` | `GetBoardBoundingBox(BBBM_BOARD_EDGES_ONLY)` (`BC:659`) | covered |
| Page size (the helper parses `(paper …)` from the file) | `GetPageSettings` (`EC:459`) | covered |
| `fp.Move`, `trk.Move`, `zone.Move` (fill and teardrops included, no refill), `drw.Move` | No translate RPC. Rewrite every item's coordinates with `UpdateItems`: footprint position; track start, mid and end; zone outline plus `filled_polygons` (read when `filled=true`, `zone.cpp:521`); every shape's points. | partial (bulk) / unverified (fills keep without a refill) |
| `ds.SetGridOrigin`, `SetAuxOrigin` | `SetBoardOrigin` (`BC:163-185`) | covered |

### `upgrade_legacy`

| Op | IPC equivalent | Status |
|---|---|---|
| `LoadBoard` of a KiCad 4/5 board, then `SaveBoard` writing the `.kicad_pro` with the migrated net classes | Preload or `OpenDocument`, then `SaveDocument`. A headless save also writes the project (`headless_pcb_context.cpp:109-129`). | unverified |
| `board.m_LegacyNetclassesLoaded`; read `m_NetSettings` classes | Classes: `GetNetClasses`. The legacy flag: none. | partial |

### Counted totals

The table in "Summary" comes from counting the 76 rows above. A row with two statuses counts as
the weaker one, in the order missing, unverified, partial, covered. Two of the covered rows
behave differently from 10.0.8 (the DSN job and `ImportSpecctraSession`; see "Specctra path").

Every distinct SWIG entry point the helper uses appears in at least one row:

- 217 distinct methods and constructors, 1,157 call sites;
- 230 `pcbnew.*` module references, which are what the "about 228 calls" estimate counted.

The module-level inventory per function was regenerated with:

```bash
awk '/^def /{fn=$2; sub(/\(.*/,"",fn)} {while (match($0,/pcbnew\.[A-Za-z_][A-Za-z0-9_]*/)) {print fn": "substr($0,RSTART,RLENGTH); $0=substr($0,RSTART+RLENGTH)}}' eda-agent/src/eda_agent/placer/io/kicad_pcbnew_helper.py | sort | uniq -c
```

## Migration size

| Work | Helper lines it replaces | Estimate |
|---|---:|---|
| Upstream transport: drop the fork assumptions in `kicad11_ipc.py` (descriptor built from the RC's `api/proto`, no `--idle-exit`, generic `kicad-cli` discovery); server lifecycle; one server per export (B1) | – | 3-4 days |
| Data operations: strip, delete, create with our UUIDs, pose, flip, lock, rules, net classes, origin, save, refill | ~700 | 1-1.5 weeks |
| Specctra path on `ImportSpecctraSession` / DSN job: drop the two obsolete workarounds, port `_restore_via_drills`, settle the fixed-copper dedupe; delete `ses_ipc_import.py` | ~280 | 3-4 days |
| Client-side geometry layer (`shapely`): item and pad polygons with clearance, booleans, inflate, board outline with holes, courtyards, filled-area hits, dangling prune, ECO strip | ~900 | 1.5-2 weeks |
| Silkscreen cleanup on IPC (bounding boxes batched, glyph shapes) | ~1,120 | 1-1.5 weeks |
| Connectivity substitute (DRC-task unconnected count, or a ratsnest from `GetConnectedItems`) and a check that its numbers match 10.0.8 | ~60 | 3-5 days |
| Parity harness: the same corpus boards through 10.0.8 SWIG and 11 IPC, comparing the Board IR, the DSN, unrouted counts and DRC | – | 1-1.5 weeks |
| **Total** | **~3,060 of 3,286** | **about 5-8 engineer-weeks** |

The engine above the backend seam (`backend.py`: `KiCadBackend`, the Board IR, `placer-core`)
does not change. The backend seam already exists. Its contract is too small: it covers read,
write, `export_dsn`, `import_ses` and `refill_zones`. Everything else calls `run_helper` directly:
`route/check.py` (prepare, finish, sanitize, lock, heal, prune, return vias), `place/pipeline.py`
(silkscreen), `macro_proof.py`, `route/s6a.py` (filled hits) and `io/kicad.py`. Each of those subcommands needs its own method on
the contract.

## Recommended trigger

Switch the default backend only when **all** of these hold:

1. **A KiCad 11.0 RC exists:** an `11.0` branch or an `11.0.0-rc*` tag. From then on, the
   `api/proto` files on that branch change only by additions. Until then, every
   `Since: 11.0` message can still change (the Specctra RPCs are seven weeks old).
2. **The probe passes on the RC:**
   - `scripts/kicad11_ipc_probe.py` passes on at least `pic_programmer` and `pico_evb`;
   - the probe's B1 result is understood;
   - a parity run on the corpus shows unrouted counts and DRC within tolerance of 10.0.8.
3. **The geometry layer (B3) is done and matches the SWIG output on 10.0.8.**

Until then, keep 10.0.8 as the pinned and verified version and keep the SWIG helper frozen.
`backend.py` already says `SWIG_FROZEN`.

Work that can start now, without touching the production path:

- **The geometry layer and its parity harness, checked against 10.0.8.** It is the largest item
  and needs nothing from KiCad 11.
- **Re-pointing `kicad11_ipc.py` from the Backplane fork to upstream.** Build the descriptor
  from the protos and drop `--idle-exit`. Its "capable" check would otherwise report a working
  backend that fails on stock 10.99.
- **Running the manual probe workflow every few weeks,** to catch API churn early.

The probe workflow is cheap: one live run took under 20 minutes, most of it Freerouting.

Not a trigger: KiCad 11.0 final (about Feb 2027). That is when the API is declared stable, but
waiting until then wastes the RC window. Also not a trigger: a third-party claim, or a fork
build that "has IPC".

## Side effects on the user's boards

- **10.99 and 11 save files that KiCad 10 cannot open.** The probe only ever opens a copy in a
  temp folder. The production engine must keep working on copies too. Master has
  `kicad-cli pcb downgrade` ("Export a copy of the board readable by an older KiCad version").
  It can return results to KiCad 10 users; how much it drops (`--force`, the compatibility
  report) is unverified.
- **Unpacking the installer instead of running it** keeps the nightly from registering file
  associations, which would otherwise let a double-click open a real board in 10.99.

## Live `11.0.0-rc1` Re-Measurement (2026-12-20)

Re-tested against the official Windows release candidate `kicad-11.0.0-rc1-x86_64.exe` (build date
2026-12-15, commit `119962927dfe431dd4f1f5cd3bd637b726817410`, unpacked strictly isolated with 7-Zip
so stock KiCad `10.0.9` stayed untouched) and Freerouting `2.6.0`, using a fresh descriptor compiled
from `refs/tags/11.0.0-rc1` (`29` `.proto` files, `141,353` bytes).

### Key findings vs the 2026-12-05 nightly

1. **SWIG removal confirmed in RC1:** `bin/python.exe` is Python `3.14.9` (for IPC plugins only),
   with no `pcbnew.py`, no `_pcbnew.pyd`, no `api.desc`, and no pre-installed `kipy`/`pynng`.
2. **`kicad-cli version` quirk:** plain `kicad-cli version` prints `11.0.0` (dropping `-rc1`),
   while `kicad-cli version --format about` and IPC `GetVersion` report `11.0.0-rc1`.
   `toolchain.kicad()` now inspects `--format about` for 11.x builds so RCs are never misclassified
   as GA `11.0.0`.
3. **B1 and B4 remain unfixed in `11.0.0-rc1`:**
   - **B1 (`m_cliBoard` cache):** still present in `pcbnew/pcbnew_jobs_handler.cpp:665-681` and
     reproduced live on both `pic_programmer` (`C1`: `110490` unchanged before/after save; CLI
     `112490` in `0.33 s`) and `ADUMx165_USB_Isolator` (`C16`: `132250` unchanged; CLI `134250`
     in `0.36 s`). CLI Specctra export is now ~10x faster (`0.30-0.36 s` vs `2.8-4.7 s` on Dec 5).
   - **B4 (`aViaDrillDefault` reset):** still present at `specctra_import.cpp:217`.
4. **All 14 `kicad11_ipc_probe.py` steps passed** on both `pic_programmer` (`server_ready=1.05 s`)
   and `ADUMx165_USB_Isolator` (`server_ready=0.52 s`) with Freerouting `2.6.0` (`0` skipped items).
5. **`kicad-cli pcb downgrade --target 10.0` verified lossless on clean boards:** raw `11.0.0-rc1`
   files save `(version 20261031)` and cannot be loaded by KiCad `10.0.9`. Running
   `pcb downgrade --target 10.0 --force` takes `0.39-0.42 s`, writes `(version 20260206)` with
   `0` dropped/approximated items, and re-opens in KiCad `10.0.9` with identical DRC (`68`
   violations, `0` unconnected on `ADUMx165_USB_Isolator` when `.kicad_pro` accompanies the board).
6. **Measured speed delta (`10.0.9` SWIG subprocess vs `11.0.0-rc1` warm IPC):**
   - Board read (`ADUMx165` / `CatSniffer`): `0.95-0.97 s` (10.0.9) vs `0.55 s` cold / `0.11 s`
     warm IPC (**8.7-8.9x faster warm**).
   - 5 sequential single-footprint moves: `528-544 ms/edit` (10.0.9 subprocess) vs `56.2 ms/edit`
     warm IPC (**9.4-9.7x faster**).
   - DRC (`ADUMx165`): `1.06 s` (10.0.9 isolated CLI; `3.55-5.55 s` default user env) vs `0.59 s`
     (11 RC1 isolated CLI) vs `0.20 s` warm IPC `StartDrcTask` (**5.2x faster than isolated CLI**).
7. **Placement and routing quality parity (identical Freerouting `2.6.0`):**
   - Placement quality change from KiCad 11 alone: **0%** (`crates/placer-core` operates on our IR).
   - `ADUMx165` (8 passes, 175 nets): `174/175` routed, `5` DRC errors, `1` unconnected on both
     `10.0.9` and `11.0.0-rc1` (`66.5 s` vs `123.6 s` due to `96` vs `32` exported keepouts).
   - `CatSniffer` (6 passes, 248 nets): `202/248` routed (`49` DRC errors) on `10.0.9` vs `198/248`
     (`49` DRC errors, `3` skipped) on raw `11.0.0-rc1` CLI DSN.
8. **New RC1 capabilities proven live (`pic_programmer.kicad_pro`):**
   - Single headless `api-server` (`0.22 s` boot) opens both schematic (`0.44 s`) and PCB (`0.09 s`).
   - `GetSchematicHierarchy` (`31 ms`), `GetSchematicNetlist` (`16 ms`, `111` nets),
     `StartErcTask` (`3.53 s`, `47` violations), and headless `UpdateBoardFromSchematic`
     (`dry_run=True`, `0.42 s`, `0` errors) all succeeded.
   - New CLI tools verified: `kicad-cli pcb export png` (`1.61 s` native raster layers) and
     `kicad-cli pcb diff --format json|png` (`0.48-0.58 s`).

### Migration trigger status after `11.0.0-rc1`

Trigger #1 (an `11.0.0-rc*` tag exists) and Trigger #2 (`kicad11_ipc_probe.py` passes on the RC)
are now **MET**. Trigger #3 (**B3: `shapely` client-side geometry layer + 10.x parity harness**,
plus re-pointing `kicad11_ipc.py` from the Backplane fork to upstream) remains **UNMET**. Keep
KiCad `10.x (>= 10.0.8)` as the production backend while building B3 and upstream `kicad11_ipc.py`
in phased PRs.

