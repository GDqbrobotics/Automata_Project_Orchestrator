# Development Journal — AUTOMATA GUI Orchestrator

Keep this file brief, is meant to show the next developer the work of the last one. Latest changes paragraph always updated.  

## Current state

Working prototype: TypeScript/Vite frontend + Python orchestrator + **process-based simulation** (one simulated subsystem process per real subsystem, all MQTT).

- Launch everything: `python launch_gui.py --simulation --num-objects 3` (UI on http://localhost:3000; starts mosquitto + backend + frontend — in simulation mode the *backend* starts the `backend/simulation/*_sim.py` processes itself)
- Per-subsystem simulation toggle: in simulation mode each subsystem card has a **SIM/REAL** chip (before starting the workflow) to decide which subsystems are simulated and which are real
- Real-interface scripts: a subsystem's `metadata.interface` (R11) declares the headless startup/shutdown commands for its real interface; the orchestrator launches them (start, wake, SIM→REAL toggle / when the subsystem reports `stopped`) via `backend/services/interface_manager.py`
- Debug mode: `python launch_gui.py --debug` — subsystem inspector windows gain a panel to manually send the MQTT messages a real subsystem would publish (user-driven simulation), and the top bar reveals the **configuration wizard**
- MQTT payload formats are configurable: `backend/config/mqtt_formats.yaml` maps every message kind to payload fields, with per-subsystem overrides (R10, `backend/messaging/message_format.py`); the adapters, the orchestrator receive path and the simulated subsystems all build/parse through it
- Configuration wizard (debug mode only): 4 steps — workflow/global/object YAML, subsystem edit/add/remove, MQTT formats, review & save; backend `backend/services/config_service.py` validates, comment-preservingly patches and atomically writes, so the browser never touches files
- Scenario memory (R14): a **Keep object scenario** switch in the top bar — Stop saves a snapshot (`backend/services/scenario_store.py`), Start resumes the run (no box scan; object states live in `backend/object_states/` and are never wiped by the orchestrator constructor any more), Reset discards it; unsafe/stale snapshots refuse the resume
- Validation: `timeout 500 python backend/simulation_test.py` — **242 checks** (C14 message formats, C15 config service, C16 interface scripts, C19 scenario memory, wizard checks in C12); frontend `npm run build` clean
- Validate: `timeout 500 python backend/simulation_test.py` — **always wrap in a timeout** (a bug can make it hang forever)
- All state machines are YAML-driven: `backend/config/workflow.yaml`, `object.yaml`, `subsystems/*.yaml`, `global.yaml`. Simulated subsystems load the *same* YAML as the orchestrator. Work durations live in the subsystem YAML metadata (`work_durations`).
- The object flow is driven by `backend/orchestrator/pipeline.py` (PipelineController) from MQTT status reports — identical code path for simulated and real subsystems.
- Object workflow has an explicit `ai_processing` state between `object_going_first_position` and `XRF_analysis`: the object waits on the first position until the AI finishes extracting the XRF/Raman interest points; the analysis itself is two sequential stages, `XRF_analysis` then `RAMAN_analysis` (see Latest changes 2026-09-14 / ai_processing and 2026-10-27 / completion contract).
- Object data is stored **locally**; the local database is updated manually — there is no cloud_database subsystem (operator alias IDs are the local-database IDs).
- Imaging on the second disk position is two sequential stages, **3DI first then HSI**, handled by two subsystems: `imaging_3di` and `imaging_hsi`.
- The orchestrator's local **subsystem SM is a mirror, not a predictor**: issuing a command does NOT advance it (real subsystems lag); it only follows the state the subsystem reports over MQTT. An expected-state **discrepancy check** warns if a subsystem never reports the state it was commanded into (window: `orchestration.state_expect_timeout` in `global.yaml`, default 10 s).
- **The YAML is the single source of truth** (docs/CONFIG_CHANGE_GUIDE.md, implemented 2026-10-08): no state/event names, subsystem names, topics, durations or button rules are hardcoded in Python or TypeScript. The GUI derives its operator-button matrix, state-machine graphs, tones and display vocabulary from the same YAML, broadcast at startup; a rename in `backend/config/` is a config-only change.

## Latest changes (2026-11-27 — vision captures on object cards + flicker fixes)

- **Vision capture images on the object cards** (real vision only): when
  the vision subsystem is toggled REAL and its interface declares a `cwd`,
  the orchestrator points the frontend server at `<cwd>/captures` and every
  object card shows that object's capture (`<object_id>.jpg`, written by
  the vision system) via the backend endpoint
  `GET /api/vision-image/<object_id>` (served by the same websockets server
  through its `process_request` HTTP hook; 404 when the file is not there
  yet). The URL travels on `ObjectInfo.vision_image_url` in the status
  broadcast AND in the per-object updates; in dev,
  `frontend/vite.config.ts` proxies `/api/vision-image` to the backend port
  (`VITE_BACKEND_PORT`, injected by `launch_gui.py` — default 8080; the
  first attempt wrongly targeted 8081, a port nothing listens on).
- **websockets Response API**: the endpoint initially built
  `Response(status=..., body=...)` — the dataclass wants positional
  `(status_code, reason_phrase, headers, body)`; the TypeError was surfaced
  by websockets as a generic "Failed to open a WebSocket connection".
- **Vision captures dir follows the SIM/REAL toggle** (the actual
  "no image" bug): the directory was configured once at orchestrator start,
  when vision was still SIMULATED — the operator then toggled vision to
  REAL and the endpoint kept answering 503 while the object cards requested
  the images. The configuration now re-evaluates on every toggle
  (`_update_vision_captures_dir`); an end-to-end test proved the flow:
  start (simulated, unset) → toggle REAL → `GET /api/vision-image/object_001`
  → 200, image/jpeg.
- **GUI flicker eliminated**: the object grid, the subsystem grid and the
  alias select rebuilt their DOM on every status broadcast (several per
  second). All three now update incrementally (cards reused by key, mutable
  bits patched in place, reorder only when the order actually changed —
  `appendChild` moves nodes and forces a reflow). Hover/selection states
  survive the broadcasts.
- **End-of-round sequencing fixed** (operator report: the robot received
  `return` while still at the measurement point, then skipped the returning
  phase): the round's instrument stage is now split in two on the object
  journey — `xrf_point_reached` (actor `xrf`: the analyzer measures; its
  leave fires `robot_first/measurement_complete`) and `xrf_measure_done`
  (actor `robot_first`: the robot leaves the point; the stage ends on the
  robot's ready) — same for raman. Splitting removes the circular wait (the
  pipeline can only tell the robot the measure is done AFTER the instrument
  finishes, and the next command is issued only once the robot is back at
  ready), so the `return` command is issued when the robot is ready and the
  `returning → ready` task-chain (`actor_op: return`) runs for real
  (verified in the suite timeline: `return` → `returning` → `ready` → next
  `pick`; zero rejected commands in the full run).

## Earlier changes (2026-11-24 — staged measurement, R13+)

- **Robot measurement split into two stages** (operator request): the robot
  positions for the measurement (`measuring_xrf` / `measuring_raman`, work)
  and then reports reaching the point (its SM moves to `xrf_point_reached` /
  `raman_point_reached`); only when the instrument has measured does the
  robot return to `ready`. On the object journey the round is now
  `puntual_measurements → XRF_analysis (positioning, meta.completion_state:
  xrf_point_reached) → xrf_point_reached (instrument at the point; its entry
  action fires the measure request to the analyzer) → back to the dispatch`.
  The instrument stage completes on the **robot's ready** (not the
  analyzer's), so the next round's positioning command can never race the
  robot's return to ready.
- **Pipeline**: a single-actor stage may declare `meta.completion_state` —
  the actor state that ends the stage instead of the generic work→ready
  contract (`_reached_stage_completion`).
- **Simulator**: a work state self-completes through its `complete`
  transition or its first outgoing transition (staged chains work; a state
  that cannot self-complete still warns).
- **Wizard validation corrected** (operator question): the old rule demanded
  a *direct* transition to ready from every work state — correct intent, too
  strict letter. It is now a **reachability** check (work → … → ready,
  without detouring through error/stopped), so staged machines validate; a
  genuine dead-end is still refused. `meta.completion_state` is validated
  (must be a work state of the actor's machine). The wizard's hint text
  matches.
- **Orphan sim sweep**: `SubsystemProcessManager.start` kills leftover
  `<name>_sim.py` processes from crashed/killed earlier runs before starting
  a fresh one — zombie sims reconnected to the new broker and jammed the
  state mirrors with foreign heartbeats (the root of several flaky suite
  runs).
- **XRF real interface**: the Vanta app's startup command needs the broker
  arguments (`--broker localhost --port 1883`) and its `cwd` may carry a
  YAML-escaped space (`Vanta\ xrf`) — the interface manager now un-escapes
  it. **242/242** pass; frontend build clean.

## Next steps

1. **MQTT integration with real subsystems** — receive path is wired; still needed: reconnection/health checks, command/response correlation, retry policies.
2. **Reliability & recovery** — subsystem health checks, graceful degradation when non-critical subsystems are offline, periodic scenario snapshots (crash recovery), scenario resume across *config* changes (reconciliation).
3. **CI/CD** — automated runs of `simulation_test.py`, linting (ruff/mypy, eslint/prettier), docker compose (orchestrator + mosquitto + frontend).
4. **Enhanced UI** — alarm/notification system, data export, per-object data view (images/measurement points).
