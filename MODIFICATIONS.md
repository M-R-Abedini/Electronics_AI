# Local changes

## Unified progressive-disclosure skill (`skills/electronics-ai/`) & user command guide — 2026-11-30

- Consolidated all 12 fragmented skills into one progressive-disclosure skill (`skills/electronics-ai/SKILL.md` + modular `references/{kicad-pcb,altium-pcb,circuit-design,domains,setup}/`, `scripts/`, `tools/`, `schemas/`, `catalog/`, `templates/`), preserving all upstream MIT/Apache-2.0 notices (`notices/kicad-skills-MIT.txt`, `notices/circuit-design-skill-MIT.txt`, `UPSTREAM.json`, `THIRD_PARTY_NOTICES.md`).
- Enforced Precedence Law (`placer__*` primary KiCad engine, `assembly_only` `F.Fab`/`B.Fab` legend offload, wires-first schematics, Rules 1–20, `S6a` locked pre-route copper preservation, `center_board_on_sheet()`, and `P1–P9` visual QA) across all references without conflicting legacy router/model directives.
- Added 7 slash commands in `.claude/commands/` (`/design-pcb`, `/audit-pcb`, `/refine-pcb`, `/design-circuit`, `/new-part`, `/fab-release`, `/setup-eai`), bilingual user guides (`docs/USER_GUIDE.md`, `docs/USER_GUIDE.fa.md`), Claude Code command syncing + stale managed skill pruning in `configure_suite.py`, and automated anti-conflict/single-skill contract tests.

## Bundled companion skills & core skill synchronization — 2026-11-28

- Synchronized core Electronics AI skills (`skills/electronics-ai-pcb-layout/references/profiles/` and `skills/electronics-ai-pro-pcb-designer/references/`) with engine Rules 10–20 (IEC/EN 61010-1 outer-layer HV power routing, `S6a` mains-first pre-routing, compound `.kicad_dru` compilation, precision instrumentation thermal-EMF & AFE crosstalk enforcement, `assembly_only` silkscreen offload, and `center_board_on_sheet()`).
- Bundled MIT-licensed companion electronics skills directly under `skills/` (`kicad-core`, `kicad-10-workflow`, `kicad-highcurrent`, `kicad-highspeed`, `kicad-rf-lowpower`, `kicad-newpart`, `pcb-routing-best-practices`, and `circuit-design-skill`) with full upstream MIT notices in `notices/kicad-skills-MIT.txt` and `notices/circuit-design-skill-MIT.txt`, recorded in `UPSTREAM.json` and `THIRD_PARTY_NOTICES.md`.
- Updated `skills/kicad-10-workflow/SKILL.md` to replace a dangling relative `../grill-me/SKILL.md` link with a valid link to `../electronics-ai-pro-pcb-designer/SKILL.md`.

## Experimental P1 input/transport follow-up — 2026-11-03

- Original MIT board-contour subtraction and sourced library courtyard helpers;
  conservative omissions remain explicit and no fabrication profile is invented.
- `PCB.pas` additionally reads per-layer pad copper and analytic hole parameters,
  with section-specific outline/cutout coverage; no placement policy change.
- Session hints are excluded from physical freshness, large response ID lists
  are bounded without truncating stored evidence, and NumPy loads before stdio
  startup to avoid the measured Windows cold-import stall.
- Product/native version identifiers and the P0-v4 decision modules remain
  unchanged. This work is on the P1 review branch, without a main merge or
  replacement of the user's stable plugin installation.

## Added 2026-11-02

- Field regression fixes for `0.5.1`: independent fractional differential-pair
  rule widths with typed native readback; precise general PCB geometry export;
  V7 mechanical occupancy counts including component children; and copper
  capture diagnostics that retain unsupported evidence as partial coverage.
  `Main.pas`, `PCB.pas` and `Generic.pas` are locally modified upstream files;
  native script identity is `2026.11.01.field-fixes1`.
- Large live copper captures use a private native proof token instead of an
  escaped duplicate JSON payload. Capture timing stays outside deterministic
  evidence; the same-handler copper precondition remains before any rule edit.
- Narrow, session/window/button-bound modal recovery avoids the generic
  checkpoint deadlock for approved DRC/error buttons. Structured bounded Worker
  failures retain causes and complete pending requests without replay. Optional
  `doctor --probe-backends` checks EDA initialization without calling CAD tools.
- Windows/POSIX test fixtures, workspace pointer encoding and native-bundle CI
  ordering are corrected. Scope, remaining issues and release acceptance are
  recorded in `FIELD_FIXES_0.5.1.fa.md`.

## Added 2026-11-01

- Copper SI/PI gateway (`0.5.0` candidate): four `si_pi__` capabilities connect
  the existing EDA domain modules to saved/live PCB copper snapshots, physical
  geometry audits, qualified constraint synthesis and cross-probing. Original
  MIT geometry/snapshot/routing modules are added; existing Apache-2.0
  `design/` classifiers, calculators, audit and rule-synthesis modules are
  extended without replacing their public APIs. Upstream notices are retained.
- Native `Main.pas`, `PCB.pas` and `Dispatcher.pas` add loaded-board capture,
  violation focus and guarded managed rule batches. Script identity is
  `2026.11.01.copper-si-pi1`. Preview-bound intent, native freshness checks and
  readback do not provide transactional rollback. `LegacyCompat.pas` has a
  comment punctuation cleanup; its compatibility behavior is unchanged.
- The local Specctra workflow supports evidence-bearing constraints, protected
  critical copper and post-session geometry checks. Native Altium SES import
  remains gated. The independent OLE reader reports unsupported layouts as
  partial coverage. See [workflow and limits](docs/COPPER_SI_PI.md) and the
  root `COPPER_SI_PI_REPORT.fa.md` for verification scope.

## Added 2026-10-28

- Portable Codex plugin manifests, a clean reproducible source package and local
  marketplace, with bundled circuit-design and setup skills. Explicit adoption
  and bootstrap preserve native workspace identity; normal startup never
  installs dependencies. Private state lives outside the versioned plugin cache
  and native workers resolve against the current package on every launch.
  See [plugin installation and verification](docs/PLUGIN_PACKAGE.md).
- The gateway caches checked JSON Schema validators without changing validation
  errors or applying defaults. Prompt discovery initializes capabilities in
  parallel and does not fetch every tool schema just to enumerate prompts.
- Deployment carries the shared ignore policy and all maintained root skills.
  Generated backend/deployment manifests and repair backups remain local.
  Windows/portable CI now build and exercise the clean plugin artifact and
  planner/batch contracts. Existing upstream code and license scope are retained.

## Added 2026-10-27

- Unified `Electronics AI` stdio endpoint with lean discovery/invocation/status,
  namespaced EDA/legacy/library/cloud tools, retained original schemas/results,
  lazy workers, cancellation draining and migrated per-tool restrictions.
  Setup/deployment now support the one-connection layout; configuration migration
  backs up originals and preserves unrelated settings, worker timeouts and
  existing library allowlists. See [unified suite](docs/review/UNIFIED_SUITE_2026-10-27.md).
- Public ChilaBoard catalog/download adapter, revision/hash/license receipts and
  bounded immutable staging. Authorized local SnapMagic/SamacSys CAD downloads
  can be staged for inspection. No private provider API is assumed. See
  [cloud libraries](docs/review/CLOUD_LIBRARIES_2026-10-27.md).
- Added researched `skills/electronics-ai-circuit-design`. Modified Apache-2.0 files
  `eda-agent/src/eda_agent/design/discipline.py` and `tools/design.py` to correct
  zone/label guidance and add discoverable DesignRequirement schema while
  retaining existing response keys. Upstream notices and licenses are retained.

## Added 2026-10-26

- Batched buses/entries, same-pass parameter visibility, content-bound symbol
  caches, target-only saves, compiled topology verification, timing evidence and
  optional summary artifacts. Legacy builds group symbols by library. See
  [performance batch changes](docs/review/PERFORMANCE_BATCHES_2026-10-26.md).

## Added 2026-10-14

- Concurrent clients (`2026.10.14.queue2`): authenticated loopback FIFO admission service, foreground priority over health traffic, cancellable queued EDA requests and drained in-flight cancellation. Existing native mutex/ownership guards remain authoritative. One physical iterator pass captures components/nets/pads; immutable checksum-verified snapshots support concurrent offline analysis. Removed a large-response error-detail scan that blocked the next health probe after a successful reply. See [acceptance and timing](docs/review/CONCURRENT_CLIENTS_2026-10-14.md).

- Cross-client ownership (`2026.10.14.identity1`): Windows user/session mutex plus durable editor/runtime binding; foreign runtimes and multiple editors are refused before native dispatch. Generated scripts embed their workspace and suite pointer files are private. Antigravity/Codex environments were aligned; three two-client native read/Detach loops passed without design-file changes. See [shared engine review](docs/review/SHARED_ENGINE_2026-10-14.md) and [prioritized remaining work](docs/review/RELIABILITY_BACKLOG.md).

- Physical PCB totals and bulk component/pad/net readback replace schematic-derived board counts. Added placed-model source set/clear with native before/after readback, library-save opt-in, focused native fit, and exact ECO evidence export with incomplete-grid reporting.
- Unconfirmed health/startup timeouts cannot authorize a second script. Desktop barriers propagate faults; explicit manual-stop recovery archives stale markers. Process-exit recovery preserves unbound newer sessions. Native acceptance and remaining limits are recorded in [PCB transfer review](docs/review/PCB_TRANSFER_2026-10-14.md). Script version: `2026.10.13.transfer1`.
- Iterative live review corrected stock split-button recognition and text setters that could rename labels. Health errors are preserved through asynchronous checks; native dirty-flag detection is explicitly incomplete. Three start/read/Detach cycles passed after verified manual Stop and marker recovery.

## Added 2026-10-11

- Native script `2026.10.11.lifecycle1`: close design projects once outside the polling loop, with confirmed shutdown, focused-owner checks and request-specific native readback; retain ownership on modal/timeout without replay. Unregister deleted components and invalidate compiled caches to remove multipart ghosts. Require an editor-thread WM_NULL round trip after final completion before engine handover. Forced compile saves only its target project. Native Standard project-member save replaces the unreliable dirty-flag optimization; it persists edits missed by the SDK flag but can rewrite clean members. See the [native acceptance evidence and limits](docs/review/DISPLAY_AUDIO_2026-10-11.md).
- Native script `2026.10.11.closeguard1`: refuse design-project close inside the polling handler before saving or changing focus, following an AD26 hang. Use Detach and native Close Project until an automatic close path is validated. Disabled-window diagnostics expose undetected blockers, and the dialog driver no longer reports completion while the main window remains disabled. Detach propagates shutdown failure and only reports success after the coordinator confirms its final session-bound shutdown marker.
- Native script `2026.10.11.schematic1`: verify placed footprint implementation and PCB entity links; count requested parameter stamps separately from multipart symbol instances; normalize sheet-symbol bounds and verify entry coordinates; expose compile masks; apply effective custom-sheet dimensions; render annotations and only the active symbol part. Disable unsafe replication before mutation. Save only dirty project members and support explicit project targeting for new sheets without overwriting existing files.
- Bind both Python wrappers to one persisted workspace identity, reject conflicting startup configuration, and compare the native content-addressed script project with the configured source generation. Setup emits matching environment values for both clients. Native acceptance evidence and remaining investigations are in [display/audio review](docs/review/DISPLAY_AUDIO_2026-10-11.md).

## Added 2026-10-10

- Native script `2026.10.10.lifecycle1`: distinguish generated EDA/legacy project names, record ownership and expected file hashes, and close verified old generations and completed sandboxes before publishing readiness. Script-project close loads and focuses a source editor, verifies its project owner, confirms removal and restores previous focus. The executing project is excluded; changed files, membership counts and any resident source editor block automatic closure. In AD26, `SetModified(True)` on a script editor read back as false; cleanup therefore preserves open source buffers regardless of that flag. Deploy the new `script_projects.py` registry with the wrappers. Source snapshots remain on disk; repeated validation reuses hashes keyed by file size and modification time.

- TextFrame Corner writes now use the typed ISch_TextFrame interface, matching the already supported read path. The old setter accepted the name but did nothing. The LCD note was resized away from signal ports and read back at 18200mil. A regression checks that the declared interface and write dispatch both exist. During local development a misplaced duplicate TF declaration failed native compilation; it was corrected before release, the error dismissed, and the bridge restarted with matching reviewed templates.

- EDA native script `2026.10.10.review6`: guard schematic `Name` reads/writes by interface type, add `eNote` to generic CRUD, and implement custom sheet size with `UseCustomSheet` instead of the nonexistent `eSheetCustom` enum. Standard sheet selection explicitly disables custom dimensions.
- `Gen_BatchModify` now reads `matched` from the child response's `data` object. The JSON parser intentionally reads direct members; the former envelope-level lookup returned zero after a successful mutation. Failed child operations retain `operation_failed` instead of becoming an unmatched filter. A single modern operation is recognized by its `scope=` prefix even when no `~~` separator is present. No automatic replay was added.
- Native AD26.10.1 validation: unsupported sheet-symbol `Name` is unreadable without stopping the bridge; notes can be queried/deleted; a 23300x16500mil custom Core sheet survives save/reopen and has no sheet-boundary ERC findings. Five library pin writes returned five matches and their types were read back from the saved library. A single C131 operation returned one match; a single missing-document operation preserved the NO_SCHEMATIC child error. `app_ping` confirms deployed/bundled version equality.
- Validation: 55 focused pytest tests passed (`test_sch_properties_match_their_interface`, `test_delphiscript_lint`, `test_version_is_consistent`, `test_batch_tools`); monolithic build lint scanned 11 units with zero errors/warnings. No Computer Use fallback was needed.
- Open limitations: `lib_reload_library` is PCB-library specific; its SchLib invocation closed the document but reported reopening failure. `app_save_all` can write loaded libraries as well as project sheets; check `still_dirty` and independently verify critical edits from saved/reopened data. Neither issue is claimed fixed here.

## Added 2026-10-09

- Second external review: allow explicit manual recovery from corrupt legacy ownership while retaining the marker for diagnosis; validate settings and Pascal templates even under optimized Python; classify keepalive by thread identity. Add direct-pytest bootstrapping, portable regression CI and installation-independent stdio smoke checks. Synchronize four README pages and document license scope. See [verified claims](docs/review/SECOND_ANALYSIS_2026-10-09.md).

- External analysis: fix legacy JSON punctuation/escapes and native direct-member lookup, reject unsupported input before publication, protect 23 iterator scopes, and bound Rust stdin frames to 64 MiB. The snippet sandbox now generates matching private paths, retains ownership until native completion, avoids shell launch and leaves dialogs for the operator. See [claim-by-claim findings and native validation](docs/review/EXTERNAL_ANALYSIS_2026-10-09.md). EDA script version: `2026.10.09.review1`.

- Follow-up: cancellation during engine stop/start now drains the worker under the shared lock before propagating cancellation (asyncio and AnyIO). Launch state is validated and published atomically; malformed state fails with manual recovery instructions. Installed live tests verified legacy read-only handover, idle release/recovery, and cancellation during real native stop/start.

- Legacy handover now requires the current editor session's final clean-shutdown acknowledgement. Ping timeouts and stop-file consumption no longer authorize a second script launch; pending stop files are withdrawn on failure. See [targeted review, open findings and regression evidence](docs/review/REVIEW_2026-10-09.md).

## Added 2026-10-08

- Performance follow-up (`2026.10.08.perf1`): native clean-stop/session acknowledgements avoid five seconds of failed probes after idle release. Editor-session, modal, legacy ownership, busy-handler and launch-cooldown guards still apply. Background health traffic uses a nonblocking lock and a one-second maximum wait; plain foreground ping reuses its confirmed health response. Minimal mode now lazily builds exact FastMCP schemas and validates arguments; CLI selection no longer re-execs past the coordination wrapper. Setup exposes `--toolset`; read-only measurements and regression evidence are in [performance review](docs/review/PERFORMANCE_2026-10-08.md).

- Storage/variant follow-up: installed-directory deployment with dependency manifest and initialization checks; project-definition save and close now verify native focus; `proj_save` verifies persisted document/variant metadata. Native variant GUIDs/display descriptions, guarded creation/switching and bulk fitted-state updates are supported with backups and native readback. Zero-limit semantics, unsupported owner-property rejection and typed TextFrame queries are corrected. See [validation and workflow](docs/review/STORAGE_VARIANTS_2026-10-08.md). Script version: `2026.10.08.storage3`.

- Native-save follow-up: added `engine_idle_release_ms` (default 2000; 0 disables), independent of the legacy disconnect timer. Background pings do not renew it. Foreground preflight reserves enough time for the actual command. Release occurs between handlers, without saving documents. The coordinated entry point restarts the loop on demand.
- Startup now publishes `bridge-ready.json` after request purges and form initialization; the coordinator waits for it before publishing a launch probe. This removes the startup-request race exposed by short idle release. Normal shutdown removes the marker, and Python background keepalive treats its absence as idle release rather than a fault.
- Script version is `2026.10.08.local2`. Tests cover configuration migration, foreground reservation, startup readiness and live release despite repeated pings, followed by automatic recovery. User-confirmed native Ctrl+S worked immediately after releasing the previously held engine.

- Follow-up transport review: legacy commands persist editor-session ownership and require a request-specific final completion acknowledgement before EDA handback. Timeout/cancellation withdraw unconsumed requests and retain unresolved ownership; a confirmed editor restart or explicit manual-stop reset can retire it. Generic bridge errors no longer open blocking error dialogs.
- The schematic builder validates all pipe-delimited fields and uses strict cp1252 encoding before writing. Each build uses unique specification/pin-map paths in the configured per-user exchange; Pascal receives those paths explicitly. Public shared paths and stale pin-map reuse are removed from this workflow.
- EDA response envelopes now require a matching request ID, boolean success, valid protocol version type and structured failure fields. Progress ownership no longer expires after 600 seconds: markers are compared with the editor process start time, and uncertain current-session markers block relaunch.
- Acceptance tests for all five findings are in `tests/test_review_fixes.py`; review evidence and manual recovery instructions are in `docs/review/TRANSPORT_FINDINGS_2026-10-08.md`.

- `bridge_coordination.py`: a busy handler now rejects subsequent dispatch instead of allowing another request to queue. The second health-check race has the same guard.
- `eda-agent/src/eda_agent/bridge/altium_bridge.py`: remove an unconsumed request when polling exits, including timeout/modal errors. Already-consumed edits cannot be cancelled; their progress markers remain intact. No automatic replay was added.
- `eda-agent/src/eda_agent/bridge/payload.py`: reject JSON parameter text above U+00FF before publication instead of silently substituting `?`. Nested keys/values and batch strings are covered; external batch files are outside this check. This does not implement Unicode transport.
- `proj_sync_pcb` requires `allow_modal=True`. The transport also rejects direct `project.update_pcb` calls without an explicit boolean opt-in. The native ECO dialog remains interactive.
- New regressions in `tests/test_transport_safety.py`; stdio smoke additionally checks that default ECO invocation sends no command. No Altium Pascal code or hardware design was modified.

## Added 2026-10-07

- Independent MIT-licensed connectivity verification modules and four read-only MCP tools: canonical snapshots, exact pin contracts, connectivity diffs, and bidirectional schematic/PCB pad parity. Full net names are preserved; incomplete inputs cannot pass; NC and extra-pad waivers require explicit intent. Registered with the existing Altium full/minimal toolsets, with no new dependencies or Pascal changes. See `CONNECTIVITY_VERIFICATION.md` and `eda-agent/tests/design/test_connectivity_contracts.py`.

Upstream authorship and license files are retained. `UPSTREAM.json` records the source snapshots imported into this repository. The following changes were made for this distribution by M-R-Abedini:

- `eda-agent/src/eda_agent/bridge/process_manager.py`: select the visible Altium editor instead of the first transient X2 process.
- `eda-agent/src/eda_agent/ui/windows.py`: import the ctypes names used by mouse operations.
- `eda-agent/scripts/altium/{Main,StatusForm,Dispatcher}.pas`: hide the monitor on X; keep explicit Detach; log stop reasons; local script version `2026.10.06.local1`.
- `coffeenmusic/server/main.py`: support current FastMCP initialization; direct subprocess launch without a shell; stderr diagnostics; noninteractive configuration validation; atomic requests; complete JSON response polling without content rewriting or command replay; request/response IDs; per-user exchange path.
- `coffeenmusic/server/AltiumScript/Altium_API.pas`: exchange-directory template populated in generated runtime scripts; echo the request ID in responses.
- New root configuration, setup and coordination modules: shared engine lock, guarded recovery, restored EDA control after legacy calls, portable per-user runtime, content-addressed script projects, regression tests and setup documentation.

Historical releases retained the external Rust library-server snapshot. In the 0.4.0 source tree that implementation, binary build and crate source archive were removed. Original Python library codecs implement the public interface contract using independently generated synthetic probes. Historical tags and their licensing remain unchanged. No claim is made that every Altium version has been exercised.
# 2026-10-28 — Free desktop product preview

PR #13 was merged as baseline 0.2.0 before this work. Added electrical value
normalization, conservative gateway disk checkpoints and restore guards,
read-only sourcing/cache/adapters, local Freerouting orchestration, opt-in
structural dataset APIs, multi-client setup and self-contained runtime
migration, and an offline Windows installer build pipeline. Native document
listing now includes the owning project path for checkpoint coverage; native
script identity bumped accordingly. Upstream notices/licenses remain intact.
Native SES exchange and automatic Global Projects preference persistence are
capability gaps documented explicitly; no invented registry/API contracts.


## 0.4.0 native library and transport unification

- Added original MIT Python OLE2, SchLib and PcbLib codecs and a 34-tool library service.
- Retained 37 MIT legacy interfaces through EDA compatibility adapters and one native transport.
- Removed the retired library source tree, Rust/crate build and source archive from package and installer closure.
- Plugin distributions include only the needed MIT legacy helpers and Apache-2.0 EDA source, with notices.
- CI runs complete root and EDA test suites and reproducible clean-package smoke checks.
- Complete compatibility sequences preserve unit normalization, private runtime
  configuration and checkpoint metadata. Concurrent relative moves and cancelled
  operations have regression coverage.
- Native JSON output preserves UTF-16 escape units; quoted CSV net names remain
  intact, and class membership is checked rather than assuming a mutation succeeded.
- Existing modal consent and cross-document hints are enforced at the native
  boundary. Counts, simulator metadata and release documentation were synchronized
  while running the complete EDA regression suite.
- Verification results and coverage limits are recorded in `docs/STEP1_VERIFICATION.md`.


## 0.6.0 evidence-bound PCB placement

- Reused the existing placement solvers and copper geometry/audit, adding source-qualified conditional profiles and exact plan-bound native placement.
- Extended design sessions with an explicit placement-review workflow; caller stage claims do not pass verified placement gates.
- Disabled optimizer reruns through the old apply flag, retained preview compatibility, and added freshness, checkpoint and readback contracts.
- Added native rule participation metadata, bounded idempotent placement batches and an adaptive PCB layout Skill.
- Unsupported unsaved-buffer recovery, 3D, full DRC and simulation remain explicit coverage limits.

## 0.7.0 Electronics AI / P0 hard cut

- Unified the working repository at `D:\project\Electronics_AI` and renamed the product, repository, plugin, marketplace, runtime and three skills consistently.
- Removed the37 legacy API adapters, their contracts/server/native units, old setup/migration/overlay paths, unused preview-apply/export-size arguments and obsolete pairwise UI route. Retained only the useful MIT ANSI validator with its copyright and complete terms.
- All PCB operations resolve an explicit loaded target. Nested gateway calls retain the target and reject conflicting document paths before dispatch.
- Fixed DelphiScript's reserved `Stored` identifier; added45-second initial connection grace with normal idle release after the first real request. Ownership proofs and no-replay behavior remain enforced.
- P0 v3 uses fixed feasibility, per-pair power/return path, signal wirelength and optional alignment tiers. Partial geometry is unknown; free pads remain stationary obstacles; any Tier1 regression rejects the candidate.
- Bootstrap creates a fresh private regular-wheel environment; release payloads exclude private analyses/tools and retired binaries. The current surface is519 capabilities in9 namespaces plus3 discovery tools.
- Windows endpoint publication now retries a bounded transient sharing denial without treating uncertain ownership as an absent queue.


## 2026-11-04 — Electronics AI 0.8.0 / P1

Original MIT P1 modules: `eda-agent/src/eda_agent/design/placement_p1.py` and
`cluster_placement.py`. Updated the MIT placement evaluator, gateway and exact
rectilinear subtraction for explicit versioned engineering envelopes, captured
board-rule provenance, analytic layer/slot geometry and unchanged-baseline ECO
handling. Existing upstream Apache-2.0 placers/motif recognition are reused;
no upstream license notices were removed. P0 remains explicitly selectable.
Updated package/native version metadata, skill references and schema export.
Added synthetic regressions and isolated cancellation tests from the real FIFO
admission service without weakening cancellation or lock ownership assertions.
Real disposable-board Apply/readback/stale/Locked/Restore evidence is private;
the Persian P1 report separates it from blocked whole-board solver proposals.


## 2026-11-04 — 0.8.1 scoped placement spike

Added explicit per-board user-intent placement allowances and placement-stage
handling of still-unknown routed decoupling evidence; default P1 remains strict.
Aligned envelope/cutout evidence field names with the requested spike contract.
Only focused placement regressions were used for this patch.


## 2026-11-04 — 0.9.0 copper-aware cluster operations

Added freshness-bound, idempotent in-memory placement compensation through the
same Delphi actor. Added exact/bounded per-layer pad clearance against tracks,
arcs, vias and poured copper, explicit routed-attachment reporting and a bounded
joint passive search. Added the targeted copper-loop audit over existing SI/PI
modules, native polygon-child net bindings, section-specific region coverage and
an exact hole spatial index. Incomplete routing stays unproven; detaching routes
is blocked unless an explicit board-scoped placement-only trial permits it.
Old gate revisions cannot authorize edits under the new copper checks.
Only short focused regressions and disposable-board live checks were run.


## 2026-11-04 — 1.0.0 systematic subcircuit placement

Added a four-stage proposal engine over the existing immutable board model,
real pad/copper geometry, MST diagnostic and evidence-bound native actor.
Explicit roles cover decoupling, series/pull/feedback, crystal/oscillator,
inductor and diode parts. Scoped metric nets retain remote endpoints; source
weights, computational grid, escape dimensions and role-distance policies stay
explicit. Obstacle-edge slots and existing-pose neighborhoods preserve narrow
legal regions. Uniform-angle/pitch banks remain conditional on earlier tiers.
The same engine is exposed by the pure EDA systematic preview without reserving
the live editor; the numerical extension initializes before worker threads.

Targeted compensation validates document/object identity, expected poses and
locks without a full-board scan. Native scalars/target interfaces are resolved
once, the batch has one balanced update scope and authoritative final readback.
Unrelated edits are preserved and full-board evidence must be revalidated. A
bounded interactive lease follows managed Apply; reverting restores ordinary
idle handover. Native restarts use the worker-pinned script project.

Native component-group membership binds footprint polygon voids to their real
owners. Post-readback permits only the captured owner's verified rigid motion;
free cutouts and actual routed copper remain strict dependencies. View-only
selection/zoom do not trigger pre-edit checkpoints. Only short targeted tests
and disposable-board live checks were used; no routing changes were requested.
