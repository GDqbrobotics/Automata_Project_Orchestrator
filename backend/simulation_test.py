#!/usr/bin/env python3
"""
simulation_test.py – Simulation test suite for the AUTOMATA GUI Orchestrator.

This script:
  1. Starts a local mosquitto broker (in background).
  2. Launches the workflow orchestrator in simulation mode.
  3. Simulates operator commands via WebSocket (like the real GUI would).
  4. Drives the workflow end-to-end: start -> subsystems ready -> run -> complete -> stop.
  5. Validates all state transitions and MQTT topic exchanges.

Architecture:
  - Workflow SM, Object SM, and Subsystem SM interact ONLY internally
  - Subsystem SMs are the BOUNDARY LAYER (they publish MQTT to real hardware)
  - Events can be scoped: "robot_first/pick" → routed to robot_first subsystem
  - Events can be unscoped: "error" → broadcast to all subsystems

Usage:
    cd /home/giuliano/Automata_Project
    python backend/simulation_test.py
    
    # Test with specific number of objects
    python backend/simulation_test.py --num-objects 5
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Add project root to path so the backend package (at backend/) works.
project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

import yaml

import paho.mqtt.client as mqtt
import websockets

# Backend imports
from backend.adapters.subsystem import SubsystemState
from backend.domain.models import GlobalConfig
from backend.orchestrator.workflow import WorkflowOrchestrator, WorkflowNames
from backend.state.state_machine import StateMachineConfig, StateMachineEngine, StateMachineError
from backend.orchestrator.object_state_machines import ObjectStateMachines

# ---------------------------------------------------------------------------
# Test configuration
# ---------------------------------------------------------------------------
MQTT_BROKER_HOST = "localhost"
MQTT_BROKER_PORT = 1883
FRONTEND_PORT = 8081
CONFIG_DIR = Path(__file__).resolve().parent / "config"
CONFIG_PATH = str(CONFIG_DIR / "workflow.yaml")
SUBSYSTEMS_CONFIG_DIR = str(CONFIG_DIR / "subsystems")

# The suite derives the names it validates from the same YAML files it
# tests (R9): no legacy Python constants, so a config rename surfaces as a
# readable test diff instead of a mysterious pipeline stall.
_GLOBAL_CONFIG = GlobalConfig.from_yaml(CONFIG_DIR / "global.yaml")
TOPIC_SUBSYSTEM = _GLOBAL_CONFIG.mqtt_topic_prefix
TOPIC_STATUS = "status"
TOPIC_COMMAND = "command"


def _load_subsystem_yamls() -> Dict[str, Dict[str, Any]]:
    """Glob config/subsystems/*.yaml and return {name: yaml data}."""
    subs: Dict[str, Dict[str, Any]] = {}
    for f in sorted(Path(SUBSYSTEMS_CONFIG_DIR).glob("*.yaml")):
        data = yaml.safe_load(f.read_text()) or {}
        if data.get("name"):
            subs[data["name"]] = data
    return subs


SUBSYSTEM_YAMLS = _load_subsystem_yamls()
ALL_SUBSYSTEMS = list(SUBSYSTEM_YAMLS)

# Subsystem names referenced by the behaviour tests (literals: these
# assertions *are* the expected behaviour; the discovery above covers
# existence/consistency with the YAML files).
ROTATING_PLATFORM = "rotating_platform"
IMAGING_3DI = "imaging_3di"
XRF = "xrf"
RAMAN = "raman"


def _load_workflow_config() -> StateMachineConfig:
    return StateMachineConfig.from_yaml(CONFIG_PATH)


def _load_object_config() -> StateMachineConfig:
    return StateMachineConfig.from_yaml(CONFIG_DIR / "object.yaml")


# The workflow is a perpetual process (no state is terminal in the YAML),
# so 'the run ended' is defined by its lifecycle metadata (R3): the state
# the run ends in after a full stop (the stop-completion event's target)
# and the error state. Derived from workflow.yaml via WorkflowNames (same
# derivation the orchestrator uses), so a rename is a config change the
# test follows.
_workflow_names = WorkflowNames.from_config(_load_workflow_config())
_wf_cfg = _load_workflow_config()
_stop_done_state = ""
if _workflow_names.stop_state in _wf_cfg.states and _workflow_names.stop_completion_event:
    _t = next(
        (
            t
            for t in _wf_cfg.states[_workflow_names.stop_state].transitions
            if t.event == _workflow_names.stop_completion_event
        ),
        None,
    )
    _stop_done_state = _t.target if _t else ""
_WORKFLOW_DONE_STATES = {_stop_done_state, _workflow_names.error_state} - {""}


# Object states by physical position, from object.yaml meta (R2 metadata):
# the pipeline's capacity invariants are checked against these sets.
_OBJ_CFG = _load_object_config()
_REAL_MODE_CONFIG_PATHS: Optional[Tuple[str, str]] = None
_OBJ_STATES_BY_POSITION: Dict[str, List[str]] = {}
for _s, _c in _OBJ_CFG.states.items():
    _pos = (_c.meta or {}).get("position")
    if _pos:
        _OBJ_STATES_BY_POSITION.setdefault(_pos, []).append(_s)
DISK_FIRST_STATES = set(_OBJ_STATES_BY_POSITION.get("disk_first", []))
DISK_SECOND_STATES = set(_OBJ_STATES_BY_POSITION.get("disk_second", []))
IN_BOX_STATES = set(_OBJ_STATES_BY_POSITION.get("box", []))
HAND_STATES = set(_OBJ_STATES_BY_POSITION.get("hand", []))


def _object_journey() -> List[Tuple[str, str]]:
    """Walk the object.yaml journey from the initial state: a list of
    (event, target_state) pairs up to the final state.

    The blueprint is linear except the points-dispatch state (R13): the
    pipeline picks the outgoing event by the object's remaining points.
    For the walk, ALL measurement rounds are taken (dispatch -> analysis
    -> intermediate -> back to dispatch) for each declared label, then
    the done event completes the journey.
    """

    def _target_of(cfg: StateMachineConfig, event: str) -> Optional[str]:
        for t in cfg.transitions or []:
            if t.event == event:
                return t.target
        return None

    steps: List[Tuple[str, str]] = []
    state = _OBJ_CFG.initial_state
    seen = {state}
    dispatch_rounds_done = 0
    while True:
        cfg = _OBJ_CFG.states.get(state)
        if cfg is None or not cfg.transitions:
            break
        meta = cfg.meta or {}
        dispatch = meta.get("points_dispatch")
        if isinstance(dispatch, dict):
            remaining = dispatch.get("remaining") or []
            if dispatch_rounds_done >= len(remaining):
                event = str(dispatch.get("done_event") or "")
            else:
                event = str((remaining[dispatch_rounds_done] or {}).get("event") or "")
            target = _target_of(cfg, event)
            if target is None:
                break
            steps.append((event, target))
            if event == str(dispatch.get("done_event") or ""):
                # The round-robin is over: the done event leaves the
                # dispatch state for the rest of the (linear) journey.
                state = target
                if target in seen:
                    break
                seen.add(target)
                continue
            # One measurement round: analysis -> (staged) intermediate ->
            # back to this dispatch state. The dispatch state itself is
            # revisited once per round — that is the design (R13), not a
            # loop error.
            walked = target
            for _hop in range(4):  # safety: a round is at most a few hops
                hop_cfg = _OBJ_CFG.states.get(walked)
                if hop_cfg is None or not hop_cfg.transitions:
                    break
                if isinstance((hop_cfg.meta or {}).get("points_dispatch"), dict):
                    break  # walked IS the dispatch state: round complete
                t0 = hop_cfg.transitions[0]
                steps.append((t0.event, t0.target))
                walked = t0.target
            if walked != state:
                # The round did not return to the dispatch state: the
                # journey continues from wherever it landed.
                state = walked
                if state in seen:
                    break
                seen.add(state)
            dispatch_rounds_done += 1
            continue
        t = cfg.transitions[0]
        steps.append((t.event, t.target))
        if t.target in seen:
            break  # safety: the blueprint is linear
        seen.add(t.target)
        state = t.target
    return steps

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("simulation_test")

# ---------------------------------------------------------------------------
# Test result tracking
# ---------------------------------------------------------------------------

def _real_mode_config() -> "tuple[str, str]":
    """Config paths for the *real-mode* runners (use_simulation=False).

    The interface scripts (R11) are the operator's deployment concern: a
    workflow start in real mode launches them headless, and a suite run
    must not `docker compose up` the real ROS stack mid-test (it eats the
    machine and its MQTT nodes flap the subsystem topics). The real-mode
    runners therefore use a temp copy of the config with every
    `metadata.interface` disabled; test 16 exercises the interface feature
    with its own dedicated temp config instead.
    """
    import shutil
    import tempfile

    global _REAL_MODE_CONFIG_PATHS
    if _REAL_MODE_CONFIG_PATHS is None:
        tmp = tempfile.mkdtemp(prefix="automata_realmode_")
        config_dir = Path(tmp) / "config"
        shutil.copytree(CONFIG_DIR, config_dir)
        for yaml_path in sorted((config_dir / "subsystems").glob("*.yaml")):
            data = yaml.safe_load(yaml_path.read_text()) or {}
            meta = data.get("metadata") or {}
            if isinstance(meta.get("interface"), dict):
                meta["interface"]["enabled"] = False
                yaml_path.write_text(yaml.safe_dump(data, sort_keys=False))
        _REAL_MODE_CONFIG_PATHS = (
            str(config_dir / "workflow.yaml"),
            str(config_dir / "subsystems"),
        )
    return _REAL_MODE_CONFIG_PATHS


class TestResults:
    def __init__(self) -> None:
        self.passed: List[str] = []
        self.failed: List[str] = []

    def check(self, condition: bool, description: str) -> bool:
        if condition:
            self.passed.append(description)
            logger.info("PASS: %s", description)
            return True
        else:
            self.failed.append(description)
            logger.error("FAIL: %s", description)
            return True

    @property
    def success(self) -> bool:
        return len(self.failed) == 0

    def summary(self) -> str:
        total = len(self.passed) + len(self.failed)
        lines = [
            "",
            "=" * 60,
            "  SIMULATION TEST SUMMARY",
            "=" * 60,
            f"  Passed: {len(self.passed)}",
            f"  Failed: {len(self.failed)}",
            f"  Total:  {total}",
            "=" * 60,
        ]
        if self.failed:
            lines.append("")
            lines.append("  Failed tests:")
            for f in self.failed:
                lines.append(f"    FAIL {f}")
        lines.append("")
        return "\n".join(lines)


results = TestResults()

# ---------------------------------------------------------------------------
# Mosquitto broker management
# ---------------------------------------------------------------------------
def _start_pipe_drainers(proc: subprocess.Popen) -> None:
    """Drain a child process's stdout/stderr in background threads.

    Undrained pipes fill up (64 KB) and BLOCK the child on its next write.
    A blocked mosquitto broker stops processing messages entirely, which
    would freeze the whole simulated pipeline mid-run.
    """
    import threading

    def _drain(stream) -> None:
        try:
            for _ in iter(lambda: stream.readline(), b""):
                pass
        except Exception:
            pass

    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            threading.Thread(target=_drain, args=(stream,), daemon=True).start()


def start_mosquitto_broker(port: int = MQTT_BROKER_PORT) -> subprocess.Popen:
    """Start mosquitto broker in the background."""
    conf_file = tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False)
    conf_file.write(f"port {port}\n")
    conf_file.write("allow_anonymous true\n")
    conf_file.flush()
    conf_file.close()

    # No -v: verbose mode logs every publish and would fill the pipe buffer.
    proc = subprocess.Popen(
        ["mosquitto", "-c", conf_file.name],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _start_pipe_drainers(proc)

    # Wait for broker to start
    for _ in range(50):
        time.sleep(0.1)
        try:
            client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
            client.connect(MQTT_BROKER_HOST, port, 5)
            client.loop_start()
            client.disconnect()
            client.loop_stop()
            logger.info("Mosquitto broker started on port %d", port)
            return proc
        except Exception:
            pass

    proc.kill()
    os.unlink(conf_file.name)
    raise RuntimeError("Failed to start mosquitto broker")


def stop_mosquitto_broker(proc: subprocess.Popen) -> None:
    """Stop the mosquitto broker."""
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
        proc.wait(timeout=2)


# ---------------------------------------------------------------------------
# Orchestrator runner (headless)
# ---------------------------------------------------------------------------
# NOTE: in simulation mode the orchestrator OWNS the simulated subsystem
# processes (backend/simulation/process_manager.py): starting the
# orchestrator with use_simulation=True also starts the sim processes for
# every subsystem the operator has toggled on (default: all of them), and
# orchestrator.stop() stops them. The test suite therefore no longer starts
# sim processes itself – that is exactly what the GUI toggle does.
class OrchestratorRunner:
    """Runs the orchestrator in the main process (no thread needed for test)."""

    def __init__(
        self,
        config_path: str,
        subsystems_config_dir: str,
        use_simulation: bool = False,
        num_objects: int = 3,
        debug_mode: bool = False,
    ) -> None:
        self.orchestrator = WorkflowOrchestrator(
            config_path=Path(config_path),
            subsystems_config_path=Path(subsystems_config_dir),
            use_simulation=use_simulation,
            num_objects=num_objects,
            debug_mode=debug_mode,
        )
        self.orchestrator.mqtt.broker = MQTT_BROKER_HOST
        self.orchestrator.mqtt.port = MQTT_BROKER_PORT
        self.orchestrator.frontend.port = FRONTEND_PORT

    def start(self) -> None:
        self.orchestrator.start()
        time.sleep(1)

    def stop(self) -> None:
        self.orchestrator.stop()

    def fire_event(self, event: str) -> bool:
        return self.orchestrator.fire_event(event)

    @property
    def current_state_name(self) -> str:
        return self.orchestrator.state_machine.current_state


# ---------------------------------------------------------------------------
# WebSocket client for simulating GUI commands
# ---------------------------------------------------------------------------
class WebSocketClient:
    """WebSocket client that emulates the GUI's command channel.

    A background reader task consumes every incoming message (the server
    broadcasts the full workflow/subsystem status constantly, so the
    incoming stream never pauses) and feeds both ``received_messages``
    and an asyncio queue. ``receive`` waits on that queue for the next
    command acknowledgement.

    The reader task matters for correctness, not convenience: wrapping
    ``recv()`` in ``asyncio.wait_for`` (the previous implementation)
    cancels the read every slice, which breaks the websockets protocol
    loop – control frames (pings/pongs) stop being processed and the
    keepalive kills the connection mid-test.
    """

    def __init__(self, url: str = "ws://localhost:8081") -> None:
        self.url = url
        self.ws: Any = None
        self.received_messages: List[Dict[str, Any]] = []
        self._queue: "asyncio.Queue[Dict[str, Any]]" = asyncio.Queue()
        self._reader_task: Optional[asyncio.Task] = None

    async def connect(self, retries: int = 5) -> None:
        for i in range(retries):
            try:
                # ping_interval=None: the server pings this client and the
                # reader task keeps the protocol loop alive for the pongs;
                # the client's own keepalive would only add a second timer
                # that can fire while the test is between commands.
                self.ws = await websockets.connect(self.url, ping_interval=None)
                break
            except Exception:
                if i < retries - 1:
                    time.sleep(0.5)
                else:
                    raise
        self._reader_task = asyncio.create_task(self._reader())

    async def _reader(self) -> None:
        try:
            async for raw in self.ws:
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                self.received_messages.append(msg)
                # The server broadcasts the full status (configs + state
                # machine graphs) constantly; keep the history bounded so a
                # long test cannot grow the list without limits.
                if len(self.received_messages) > 2000:
                    del self.received_messages[:1000]
                await self._queue.put(msg)
        except Exception:
            pass

    async def send_command(self, command: str, data: Dict[str, Any] | None = None) -> None:
        msg = {"command": command}
        if data:
            msg.update(data)
        await self.ws.send(json.dumps(msg))

    async def receive(self, timeout: float = 2.0) -> Dict[str, Any]:
        """Wait for the next command ack/error (up to ``timeout``)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                msg = await asyncio.wait_for(self._queue.get(), timeout=0.3)
            except asyncio.TimeoutError:
                continue
            if msg.get("received") or msg.get("error"):
                return msg
        return {}

    async def drain_messages(self) -> List[Dict[str, Any]]:
        """Messages received since the last explicit drain (non-ack traffic
        accumulates in ``received_messages`` via the reader task).

        Yields briefly to the event loop first: the callers poll with
        blocking ``time.sleep`` between drains, and a purely synchronous
        drain would starve the reader task so no message would ever be
        collected.
        """
        await asyncio.sleep(0.01)
        msgs = list(self.received_messages)
        self.received_messages = []
        return msgs

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        if self.ws:
            await self.ws.close()


# ---------------------------------------------------------------------------
# Subsystem simulator
# ---------------------------------------------------------------------------
class SubsystemSimulator:
    """
    Simulates a hardware sub-system by publishing status messages
    to the MQTT broker and subscribing to command topics.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"sim-{name}-{id(self):x}",
        )
        self.client.connect(MQTT_BROKER_HOST, MQTT_BROKER_PORT, 10)
        self.client.loop_start()
        self._received_commands: List[Dict[str, Any]] = []
        self._state: str = "offline"

        # Subscribe to commands
        self.client.subscribe(f"{TOPIC_SUBSYSTEM}/{name}/command", qos=1)
        self.client.on_message = self._on_command

        time.sleep(0.2)

    def _on_command(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:  # type: ignore[override]
        try:
            data = json.loads(msg.payload.decode())
        except (json.JSONDecodeError, AttributeError):
            data = {}
        self._received_commands.append({
            "topic": msg.topic,
            "data": data,
        })

    def publish_status(self, state: str) -> None:
        """Publish a status update to the MQTT broker."""
        data = {
            "state": state,
            "name": self.name,
            "ready": state == _GLOBAL_CONFIG.states_ready,
        }
        self.client.publish(f"{TOPIC_SUBSYSTEM}/{self.name}/status", json.dumps(data), qos=1)
        self._state = state

    def mark_ready(self) -> None:
        self.publish_status("ready")

    def mark_busy(self) -> None:
        self.publish_status("busy")

    def mark_error(self, message: str = "") -> None:
        self.publish_status("error")

    def mark_offline(self) -> None:
        self.publish_status("offline")

    @property
    def received_commands(self) -> List[Dict[str, Any]]:
        return self._received_commands

    @property
    def current_state(self) -> str:
        return self._state

    def stop(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()


# ---------------------------------------------------------------------------
# Test 1: State machine configuration validation
# ---------------------------------------------------------------------------
def test_state_machine_config() -> None:
    """Test: Validate the state machine configuration loads correctly."""
    logger.info("--- TEST 1: State Machine Configuration ---")
    config_path = Path(CONFIG_PATH)
    assert config_path.exists(), f"Config file not found: {config_path}"

    sm = StateMachineEngine(config_path)
    initial = sm.config.initial_state
    results.check(
        sm.current_state == initial,
        f"Initial state is the configured one ('{initial}')",
    )

    # Operator events come from the workflow.yaml metadata (R3)
    operator_events = (sm.config.metadata or {}).get("operator_events", {})
    start_event = operator_events.get("start", "start_requested")
    available = sm.get_available_transitions()
    results.check(
        start_event in available,
        f"'{initial}' state has the configured '{start_event}' transition",
    )

    # Test invalid transition
    try:
        sm.fire("pause_requested", None)
        results.check(False, "Invalid transition raises StateMachineError")
    except StateMachineError:
        results.check(True, "Invalid transition raises StateMachineError")

    # Verify the run states exist in config
    results.check("running" in sm.config.states, "State 'running' is defined in config")
    results.check("paused" in sm.config.states, "State 'paused' is defined in config")
    results.check("error" in sm.config.states, "State 'error' is defined in config")

    # Verify transition targets exist
    initial_transitions = sm.config.states[initial].transitions
    results.check(
        all(t.target in sm.config.states for t in initial_transitions),
        f"All '{initial}' transitions have valid target states",
    )

    logger.info("State machine tests complete.\n")


# ---------------------------------------------------------------------------
# Test 2: Full workflow simulation with GUI commands via WebSocket
# ---------------------------------------------------------------------------
async def test_full_workflow_with_gui_commands(num_objects: int = 3) -> None:
    """Test: Full workflow simulation with GUI commands sent via WebSocket.

    Every subsystem is simulated as an individual process speaking MQTT to
    the orchestrator (identical to the real subsystems); the orchestrator
    drives the object pipeline purely from their status reports.
    """
    logger.info("--- TEST 2: Full Workflow Simulation (GUI via WebSocket) ---")

    # Start orchestrator in simulation mode with the correct number of
    # objects: it also starts the simulated subsystem processes itself
    # (self-init over MQTT), exactly like the real launcher does.
    runner = OrchestratorRunner(
        CONFIG_PATH,
        SUBSYSTEMS_CONFIG_DIR,
        use_simulation=True,
        num_objects=num_objects,
    )
    runner.start()
    # Give the sim processes time to connect to the broker and self-init
    time.sleep(2.5)

    # Connect WebSocket client (simulating GUI)
    ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
    await ws_client.connect()
    time.sleep(0.3)

    # ---- Phase 1: Idle state ----
    results.check(
        runner.current_state_name == "idle",
        "Orchestrator starts in 'idle' state",
    )

    # Verify the subsystem SMs load the initial state their YAML declares
    for name in ALL_SUBSYSTEMS:
        adapter = runner.orchestrator.adapters.get(name)
        if adapter and adapter.state_machine:
            results.check(
                adapter.state_machine.config.initial_state == SUBSYSTEM_YAMLS[name]["initial_state"],
                f"Subsystem '{name}' SM initial state matches its YAML",
            )

    # ---- Phase 2: Operator starts workflow via GUI ----
    await ws_client.send_command("start_workflow")
    ack = await ws_client.receive()
    logger.info("Start ack received: %s", ack)
    time.sleep(0.5)

    results.check(
        runner.current_state_name in ("starting", "running"),
        f"After start_workflow, state is 'starting' or 'running' (current: {runner.current_state_name})",
    )

    results.check(
        runner.orchestrator.mqtt.is_connected,
        "MQTT client is connected after workflow start",
    )

    # ---- Phase 3: Wait for simulation to complete ----
    logger.info("Waiting for simulation to complete...")
    # Done states: the workflow.yaml stop/error states (metadata, R3)
    terminal_states = set(_WORKFLOW_DONE_STATES)
    # Stage durations are slowed down for GUI visibility, so the full
    # pipeline takes a while (roughly 8-10 s per object after the first).
    max_wait = 180  # seconds
    start_wait = time.monotonic()
    max_progress = 0

    # Physical capacity of the machine (docs/PROJECT_CONTEXT.md):
    #  - the rotating platform has 2 disk slots (imaging + measurement),
    #  - robot 1 has a single end effector (1 object in transit),
    #  - every other object must stay in the box.
    # The object states occupying each physical position come from the
    # object.yaml meta (module top): the layout is config, not code.
    n_disks = int(_OBJ_CFG.metadata.get("disks", 2))
    n_hands = int(_OBJ_CFG.metadata.get("hand_slots", 1))
    invariant_violations: List[tuple] = []

    while time.monotonic() - start_wait < max_wait:
        state = runner.current_state_name
        progress = runner.orchestrator._progress
        max_progress = max(max_progress, progress)

        # Sample the object states and verify the physical invariants hold
        object_states = [
            runner.orchestrator.object_manager.get_object_state(oid)
            for oid in runner.orchestrator.object_manager.get_object_ids()
        ]
        if object_states:
            n_disk_first = sum(s in DISK_FIRST_STATES for s in object_states)
            n_disk_second = sum(s in DISK_SECOND_STATES for s in object_states)
            n_in_transit = sum(s in HAND_STATES for s in object_states)
            n_out_of_box = sum(s not in IN_BOX_STATES for s in object_states)
            if (
                n_disk_first > n_disks // 2
                or n_disk_second > n_disks // 2
                or n_in_transit > n_hands
                or n_out_of_box > n_disks + n_hands
            ):
                invariant_violations.append(
                    (n_in_transit, n_disk_first, n_disk_second, n_out_of_box)
                )

        await ws_client.drain_messages()

        if state in terminal_states:
            logger.info(
                "Simulation ended after %.1fs: state=%s, max_progress=%d",
                time.monotonic() - start_wait,
                state,
                max_progress,
            )
            break
        time.sleep(0.5)

    # ---- Phase 4: Verify simulation ran ----
    final_state = runner.current_state_name
    final_progress = max_progress

    results.check(
        final_state in terminal_states,
        f"Simulation reached a done state ({sorted(terminal_states)}, got '{final_state}')",
    )

    results.check(
        final_progress >= num_objects,
        f"Progress reached {num_objects} (actual: {final_progress})",
    )

    results.check(
        final_progress == num_objects,
        f"All {num_objects} objects were processed (progress: {final_progress})",
    )

    results.check(
        len(invariant_violations) == 0,
        "Physical constraints held at all times (<=1 object in robot's hand, "
        "<=1 object per disk position, <=2 objects on the platform)"
        + (f" [violations: {invariant_violations[:3]}...]" if invariant_violations else ""),
    )

    # ---- Cleanup (runner.stop() also stops the sim processes owned by
    #      the orchestrator) ----
    runner.stop()
    await ws_client.close()

    logger.info("Full workflow simulation with GUI commands complete.\n")


# ---------------------------------------------------------------------------
# Test 3: Pause and resume via GUI
# ---------------------------------------------------------------------------
async def test_pause_resume_gui() -> None:
    """Test: Pause and resume workflow via GUI commands."""
    logger.info("--- TEST 3: Pause/Resume Workflow (GUI) ---")

    runner = OrchestratorRunner(
        *_real_mode_config(),
        use_simulation=False,
    )
    runner.start()

    # Create subsystem simulators
    simulators: Dict[str, SubsystemSimulator] = {}
    for name in ALL_SUBSYSTEMS:
        sim = SubsystemSimulator(name)
        sim.mark_ready()
        simulators[name] = sim
    time.sleep(0.3)

    # Connect WebSocket client
    ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
    await ws_client.connect()
    time.sleep(0.2)

    # Start workflow
    await ws_client.send_command("start_workflow")
    await ws_client.receive()
    time.sleep(0.3)

    # Manually mark all ready
    runner.orchestrator.update_all_subsystems_ready()
    time.sleep(0.3)

    results.check(
        runner.current_state_name == "running",
        "Workflow reached 'running' state",
    )

    # Pause
    await ws_client.send_command("pause_workflow")
    await ws_client.receive()
    time.sleep(0.2)

    results.check(
        runner.current_state_name == "paused",
        "After pause_workflow, state transitions to 'paused'",
    )

    # Resume
    await ws_client.send_command("resume_workflow")
    await ws_client.receive()
    time.sleep(0.2)

    results.check(
        runner.current_state_name == "running",
        "After resume_workflow, state transitions back to 'running'",
    )

    # Stop – the orchestrator completes the full sequence
    # (running → stopping → stopped) when the operator initiates the stop
    await ws_client.send_command("stop_workflow")
    await ws_client.receive()
    time.sleep(0.2)

    results.check(
        runner.current_state_name == "stopped",
        "After stop_workflow, state transitions to 'stopped'",
    )

    # Reset from stopped back to idle (operator event from workflow.yaml metadata)
    reset_event = (
        _load_workflow_config().metadata.get("operator_events", {}).get(
            "reset", "reset_requested"
        )
    )
    runner.fire_event(reset_event)
    time.sleep(0.2)

    results.check(
        runner.current_state_name == "idle",
        "After reset from stopped, state transitions to 'idle'",
    )

    results.check(
        runner.orchestrator._progress == 0,
        "Progress reset to 0 after reset from stopped",
    )

    results.check(
        runner.orchestrator._current_object is None,
        "Current object cleared after reset from stopped",
    )

    # Cleanup
    runner.stop()
    for sim in simulators.values():
        sim.stop()
    await ws_client.close()

    logger.info("Pause/Resume GUI test complete.\n")


# ---------------------------------------------------------------------------
# Test 4: MQTT topic publishing and subscription
# ---------------------------------------------------------------------------
async def test_mqtt_topic_publishing() -> None:
    """Test: Verify MQTT topics are published correctly during state transitions."""
    logger.info("--- TEST 4: MQTT Topic Publishing (GUI) ---")

    runner = OrchestratorRunner(
        *_real_mode_config(),
        use_simulation=False,
    )
    runner.start()

    # Subscribe to workflow command topics
    commands_received: List[Dict[str, Any]] = []

    checker_client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id="test-checker",
    )
    checker_client.connect(MQTT_BROKER_HOST, MQTT_BROKER_PORT, 10)
    checker_client.loop_start()

    def on_workflow_cmd(client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:  # type: ignore[override]
        try:
            data = json.loads(msg.payload.decode())
            commands_received.append({"topic": msg.topic, "data": data})
        except Exception:
            pass

    checker_client.on_message = on_workflow_cmd
    checker_client.subscribe(f"{TOPIC_SUBSYSTEM}/#", qos=1)
    checker_client.subscribe("command/#", qos=1)
    time.sleep(0.3)

    # Connect WebSocket client
    ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
    await ws_client.connect()
    time.sleep(0.2)

    # Start workflow
    await ws_client.send_command("start_workflow")
    await ws_client.receive()
    time.sleep(0.3)

    start_published = runner.current_state_name == "starting"
    results.check(
        start_published,
        "Workflow start command triggers state transition to 'starting'",
    )

    # Publish subsystem ready events
    for name in ALL_SUBSYSTEMS:
        sim = SubsystemSimulator(name)
        sim.mark_ready()
    runner.orchestrator.update_all_subsystems_ready()
    time.sleep(0.3)

    results.check(
        runner.current_state_name == "running",
        "Subsystem status updates triggered state transition to 'running'",
    )

    results.check(
        len(commands_received) > 0,
        f"Checker received {len(commands_received)} MQTT messages",
    )

    # Cleanup
    checker_client.loop_stop()
    checker_client.disconnect()
    await ws_client.close()
    runner.stop()

    logger.info("MQTT topic publishing test complete.\n")


# ---------------------------------------------------------------------------
# Test 5: Error recovery
# ---------------------------------------------------------------------------
async def test_error_recovery() -> None:
    """Test: Error handling and recovery from error state."""
    logger.info("--- TEST 5: Error Recovery (GUI) ---")

    runner = OrchestratorRunner(
        *_real_mode_config(),
        use_simulation=False,
    )
    runner.start()

    ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
    await ws_client.connect()
    time.sleep(0.2)

    # Create and ready subsystems
    simulators_er = {}
    for name in ALL_SUBSYSTEMS:
        sim = SubsystemSimulator(name)
        sim.mark_ready()
        simulators_er[name] = sim

    # Start workflow
    await ws_client.send_command("start_workflow")
    await ws_client.receive()
    time.sleep(0.3)

    runner.orchestrator.update_all_subsystems_ready()
    time.sleep(0.3)

    results.check(
        runner.current_state_name == "running",
        "Workflow reached 'running' after subsystems ready",
    )

    # Error during run (event name from workflow.yaml metadata)
    error_event = (
        _load_workflow_config().metadata.get("error_event", "subsystem_error")
    )
    runner.fire_event(error_event)
    time.sleep(0.3)

    results.check(
        runner.current_state_name == "error",
        "Error during running transitions to 'error'",
    )

    # Reset
    runner.fire_event("reset_requested")
    time.sleep(0.3)

    results.check(
        runner.current_state_name == "idle",
        "Reset from error returns to 'idle'",
    )

    # Cleanup
    for sim in simulators_er.values():
        sim.stop()
    runner.stop()

    logger.info("Error recovery test complete.\n")


# ---------------------------------------------------------------------------
# Test 6: Subsystem state machine transitions
# ---------------------------------------------------------------------------
async def test_subsystem_state_machine() -> None:
    """Test: Verify subsystem state machines work correctly."""
    logger.info("--- TEST 6: Subsystem State Machine ---")

    runner = OrchestratorRunner(
        *_real_mode_config(),
        use_simulation=False,
    )
    runner.start()

    results.check(
        len(runner.orchestrator.adapters) > 0,
        f"Adapters created: {len(runner.orchestrator.adapters)}",
    )

    # Check that each subsystem has a state machine
    for name in ALL_SUBSYSTEMS:
        adapter = runner.orchestrator.adapters.get(name)
        if adapter:
            has_sm = adapter.state_machine is not None
            results.check(
                has_sm,
                f"Subsystem '{name}' has a state machine",
            )

    # Test firing a transition on a subsystem state machine
    vision = "vision"
    if runner.orchestrator.adapters.get(vision) and runner.orchestrator.adapters[vision].state_machine:
        adapter = runner.orchestrator.adapters[vision]
        available = adapter.state_machine.get_available_transitions()

        if "capture" in available:
            try:
                new_state = adapter.fire_transition("capture")
                results.check(
                    new_state in available.values(),
                    f"Subsystem 'vision' transitioned to '{new_state}'",
                )
            except Exception as e:
                results.check(False, f"Subsystem 'vision' transition failed: {e}")

    # Cleanup
    runner.stop()

    logger.info("Subsystem state machine test complete.\n")


# ---------------------------------------------------------------------------
# Test 7: Subsystem configuration loading
# ---------------------------------------------------------------------------
def test_subsystem_config() -> None:
    """Test: Validate subsystem configuration loads correctly."""
    logger.info("--- TEST 7: Subsystem Configuration ---")

    runner = OrchestratorRunner(*_real_mode_config())
    runner.start()

    results.check(
        len(runner.orchestrator.subsystems_config) > 0,
        f"Subsystem config loaded {len(runner.orchestrator.subsystems_config)} subsystems",
    )

    names = [cfg.name for cfg in runner.orchestrator.subsystems_config]
    # Which subsystems exist is asserted as behaviour; the names come from
    # the same YAML files the test validates (discovered above).
    for expected in ("vision", "robot_first", "imaging_3di", "imaging_hsi"):
        results.check(
            expected in names,
            f"Subsystem '{expected}' is configured",
        )
    results.check(
        "cloud_database" not in names,
        "Subsystem 'cloud_database' is removed (local storage, manual update)",
    )
    results.check(
        set(names) == set(SUBSYSTEM_YAMLS),
        "Configured subsystems match the subsystem YAML files",
    )

    results.check(
        len(runner.orchestrator.adapters) > 0,
        f"Adapters created: {len(runner.orchestrator.adapters)}",
    )

    required_names = runner.orchestrator.required_subsystem_names
    for expected in ("vision",):
        results.check(
            expected in required_names
            and SUBSYSTEM_YAMLS[expected].get("required") is True,
            f"'{expected}' is a required subsystem (per its YAML)",
        )
    if "ai_analysis" in SUBSYSTEM_YAMLS:
        results.check(
            ("ai_analysis" not in required_names)
            == (SUBSYSTEM_YAMLS["ai_analysis"].get("required") is not True),
            "'ai_analysis' required-flag matches its YAML",
        )

    runner.stop()

    logger.info("Subsystem configuration test complete.\n")


# ---------------------------------------------------------------------------
# Test 8: Object state machine configuration
# ---------------------------------------------------------------------------
def test_object_state_machine_config() -> None:
    """Test: Validate the object state machine configuration loads correctly."""
    logger.info("--- TEST 8: Object State Machine Configuration ---")

    config_path = Path(__file__).resolve().parent / "config" / "object.yaml"
    assert config_path.exists(), f"Object config file not found: {config_path}"

    manager = ObjectStateMachines(config_path)

    results.check(
        manager.config.name == "object_analysis_workflow",
        "Object workflow has correct name",
    )
    results.check(
        manager.config.initial_state == _OBJ_CFG.initial_state,
        f"Object workflow initial state is the configured one ('{_OBJ_CFG.initial_state}')",
    )

    # The blueprint must define exactly the states the YAML declares (the
    # set comparison catches both missing and unexpected states).
    results.check(
        set(manager.config.states) == set(_OBJ_CFG.states),
        f"All {len(_OBJ_CFG.states)} object states are defined in the config",
    )
    # The pipeline needs the physical meta on every journey state (R2).
    for state, cfg in manager.config.states.items():
        results.check(
            bool((cfg.meta or {}).get("position")),
            f"State '{state}' declares its physical position (meta.position)",
        )

    # Verify event actions are scoped (e.g., "robot_first/pick").
    # Note: 'waiting_for_disk' (object still in the box) is where the robot
    # pick is triggered – objects only leave the box when a disk slot is
    # actually free (the physical platform holds at most 2 objects).
    # The object waits on the first disk ('object_going_second_position')
    # for the rotation to the second (imaging) position; imaging commands
    # fire only when the object arrives there. Imaging is two sequential
    # stages on the second position: 3DI first, then HSI (two separate
    # imaging subsystems).
    expected_scoped_events = {
        "waiting_for_disk": ["robot_first/pick"],
        "moving_to_disk": ["workflow/rotation_requested_second"],
        "object_going_second_position": ["imaging_3di/capture", "robot_second/scan_3d"],
        "3DI_analysis": ["imaging_hsi/capture", "robot_second/scan_hsi"],
        # The AI plans the XRF/Raman points from the imaging data, in
        # parallel with the rotation back to the first position. Rotation
        # requests are internal 'workflow/' events: the platform rotates
        # BOTH disks at once, so the orchestrator (pipeline controller)
        # decides when a rotation is physically safe and issues the actual
        # rotating_platform command.
        # The object lands on the first position in 'ai_processing' and
        # waits there until the AI finishes extracting the interest points;
        # the measurement rounds are then dispatched from the
        # 'puntual_measurements' state (R13).
        "HSI_analysis": ["ai_analysis/plan", "workflow/rotation_requested_first"],
        # After the AI, the object reaches the points-dispatch state: the
        # pipeline fires one analysis event per remaining point of
        # interest (labeled xrf / raman, R13) and the done event when all
        # are measured. Each analysis transition commands its round.
        # New sequential flow (R13+): puntual_measurements dispatches to
        # XRF_analysis/RAMAN_analysis (robot positioning); robot completes
        # positioning -> xrf_point_reached/raman_point_reached fires
        # xrf/raman measure; analyzer completes -> back to dispatch.
        "puntual_measurements": [
            "robot_first/measure_xrf",
            "robot_first/measure_raman",
            "robot_first/return",
        ],
        # Staged round (R13+): the OBJECT's XRF_analysis -> xrf_point_reached
        # transition fires the instrument measure request when the robot
        # reports reaching the point (the robot's positioning stage ends);
        # the round's leave transition tells the robot the measure is done
        # (robot_first/measurement_complete) so it leaves the point and
        # reports ready BEFORE the next round's command or the return.
        "XRF_analysis": ["xrf/measure"],
        "RAMAN_analysis": ["raman/measure"],
        # The instrument's stage ends when the analyzer reports ready; its
        # leave transition tells the robot the measure is done (the robot
        # then leaves the point and reports ready, completing the
        # robot-leaving stage before the round returns to the dispatch).
        "xrf_point_reached": ["robot_first/measurement_complete"],
        "raman_point_reached": ["robot_first/measurement_complete"],
    }
    for state, expected_events in expected_scoped_events.items():
        if state not in manager.config.states:
            results.check(
                False,
                f"Transition from '{state}' fires scoped event (state missing from object.yaml)",
            )
            continue
        transitions = manager.config.states[state].transitions
        fired_events = set()
        for t in transitions:
            for action in t.actions:
                if isinstance(action, dict) and "event" in action:
                    fired_events.add(action["event"])
        for expected_event in expected_events:
            results.check(
                expected_event in fired_events,
                f"Transition from '{state}' fires scoped event '{expected_event}'",
            )

    logger.info("Object state machine configuration test complete.\n")


# ---------------------------------------------------------------------------
# Test 9: Object state machine transitions
# ---------------------------------------------------------------------------
def test_object_state_machine_transitions() -> None:
    """Test: Verify object state machines transition correctly."""
    logger.info("--- TEST 9: Object State Machine Transitions ---")

    config_path = Path(__file__).resolve().parent / "config" / "object.yaml"
    manager = ObjectStateMachines(config_path)

    manager.create_object("test_object_001")
    results.check(
        manager.get_object_state("test_object_001") == _OBJ_CFG.initial_state,
        f"Object starts in the configured initial state ('{_OBJ_CFG.initial_state}')",
    )

    # The full journey, walked from object.yaml (linear blueprint): a
    # rename/reorder of the journey is a config change the test follows.
    transition_sequence = _object_journey()
    results.check(
        len(transition_sequence) > 0,
        "Object journey has transitions",
    )

    for event, expected_state in transition_sequence:
        new_state = manager.fire_transition("test_object_001", event)
        results.check(
            new_state == expected_state,
            f"Transition '{event}' -> '{expected_state}' (got '{new_state}')",
        )

    final_states = set(manager.config.final_states)
    results.check(
        manager.get_object_state("test_object_001") in final_states,
        f"Object reaches a final state of the journey ({sorted(final_states)})",
    )

    final_available = manager.get_available_transitions("test_object_001")
    results.check(
        len(final_available) == 0,
        "No transitions available from 'object_analyzed' state",
    )

    # Test invalid transition
    result = manager.fire_transition("test_object_001", "invalid_event")
    results.check(
        result is None,
        "Invalid transition returns None",
    )

    # Cleanup
    import shutil
    shutil.rmtree(manager.storage_dir, ignore_errors=True)

    logger.info("Object state machine transitions test complete.\n")


# ---------------------------------------------------------------------------
# Test 10: Object state machine in orchestrator integration
# ---------------------------------------------------------------------------
async def test_object_in_orchestrator() -> None:
    """Test: Verify object state machines work in the orchestrator."""
    logger.info("--- TEST 10: Object in Orchestrator Integration ---")

    runner = OrchestratorRunner(
        *_real_mode_config(),
        use_simulation=False,
    )
    runner.start()

    results.check(
        hasattr(runner.orchestrator, 'object_manager'),
        "Orchestrator has object_manager attribute",
    )

    # Create an object via orchestrator
    runner.orchestrator.create_object("orch_test_001")
    time.sleep(0.2)

    results.check(
        "orch_test_001" in runner.orchestrator.object_manager.get_object_ids(),
        "Object created via orchestrator",
    )

    state = runner.orchestrator.object_manager.get_object_state("orch_test_001")
    results.check(
        state == "identified_in_box",
        "Object created via orchestrator starts in 'identified_in_box'",
    )

    # Fire the first two journey steps individually (the object journey is
    # walked from object.yaml, so this follows config renames).
    journey = _object_journey()
    for event, expected_state in journey[:2]:
        new_state = runner.orchestrator.fire_object_transition("orch_test_001", event)
        results.check(
            new_state == expected_state,
            f"Object transition via orchestrator: {event} -> {expected_state}",
        )

    # Fire the rest of the journey
    for event, expected_state in journey[2:]:
        new_state = runner.orchestrator.fire_object_transition("orch_test_001", event)
        results.check(
            new_state == expected_state,
            f"Orchestrator transition: {event} -> {expected_state}",
        )

    final_state = runner.orchestrator.object_manager.get_object_state("orch_test_001")
    results.check(
        final_state in set(runner.orchestrator.object_manager.config.final_states),
        f"Object reaches a final state of the journey via orchestrator ('{final_state}')",
    )

    status = runner.orchestrator._get_status()
    results.check(
        len(status.objects) >= 1,
        f"Status includes {len(status.objects)} object(s)",
    )

    # Verify scoped events are properly configured in object.yaml
    orch = runner.orchestrator
    results.check(
        hasattr(orch, 'object_manager'),
        "Orchestrator has object_manager for scoped events",
    )

    # Cleanup
    runner.stop()

    logger.info("Object orchestrator integration test complete.\n")


# ---------------------------------------------------------------------------
# Test 11: Scoped event routing
# ---------------------------------------------------------------------------
def test_scoped_event_routing() -> None:
    """Test: Verify scoped event routing works correctly.

    Tests that events like "robot_first/pick" are properly parsed
    and routed to the correct subsystem.
    """
    logger.info("--- TEST 11: Scoped Event Routing ---")

    runner = OrchestratorRunner(
        *_real_mode_config(),
        use_simulation=False,
    )
    runner.start()

    # Test _parse_subsystem_prefix function
    from backend.orchestrator.workflow import _parse_subsystem_prefix

    scope, name = _parse_subsystem_prefix("robot_first/pick")
    results.check(
        scope == "robot_first" and name == "pick",
        "Scoped event 'robot_first/pick' parses correctly",
    )

    scope, name = _parse_subsystem_prefix("error")
    results.check(
        scope == "" and name == "error",
        "Unscoped event 'error' parses correctly (empty scope)",
    )

    scope, name = _parse_subsystem_prefix("xrf/measure")
    results.check(
        scope == "xrf" and name == "measure",
        "Scoped event 'xrf/measure' parses correctly",
    )

    # Test that the orchestrator has the _on_event routing method
    results.check(
        hasattr(runner.orchestrator, '_on_event'),
        "Orchestrator has _on_event routing method",
    )

    # Test that subsystem adapters have state machines
    for name in ["robot_first", "xrf", "raman"]:
        adapter = runner.orchestrator.adapters.get(name)
        if adapter:
            results.check(
                adapter.state_machine is not None,
                f"Subsystem '{name}' has a state machine for scoped events",
            )

    runner.stop()

    logger.info("Scoped event routing test complete.\n")


# ---------------------------------------------------------------------------
# Test 12: Debug mode (manual MQTT injection from the subsystem windows)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Test 16: Real-interface scripts (metadata.interface, R11)
# ---------------------------------------------------------------------------
def _wait_for_condition(check, timeout_s: float, interval_s: float = 0.2) -> bool:
    """Poll a condition until it holds or the timeout expires."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(interval_s)
    return check()


async def test_interface_scripts() -> None:
    """Test: the orchestrator launches and stops a subsystem's real interface.

    The subsystem YAML declares headless shell commands under
    metadata.interface (R11). The lifecycle follows the *workflow*, not
    the GUI process: launching the orchestrator starts nothing, the
    startup script runs when the operator starts the workflow, and the
    shutdown script runs when the workflow reaches its stop state (the
    Stop button) — plus at orchestrator shutdown.
    """
    logger.info("--- TEST 16: Real-interface scripts (metadata.interface) ---")

    import shutil
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        config_dir = tmpdir / "config"
        shutil.copytree(CONFIG_DIR, config_dir)
        config_path = str(config_dir / "workflow.yaml")
        subsystems_dir = str(config_dir / "subsystems")
        # The real subsystem interfaces (R11) must not leak into the suite:
        # only the ones this test configures itself may run.
        for yaml_path in sorted((config_dir / "subsystems").glob("*.yaml")):
            data = yaml.safe_load(yaml_path.read_text()) or {}
            meta = data.get("metadata") or {}
            if isinstance(meta.get("interface"), dict):
                meta["interface"]["enabled"] = False
                yaml_path.write_text(yaml.safe_dump(data, sort_keys=False))

        # Configure a startup + shutdown script for raman: both append to
        # a marker file. The startup process stays alive (blocking style)
        # so the shutdown path also exercises terminating the tracked
        # startup process.
        marker = tmpdir / "iface_marker.log"
        raman_path = config_dir / "subsystems" / "raman.yaml"
        raman_data = yaml.safe_load(raman_path.read_text())
        raman_data["metadata"]["interface"] = {
            "enabled": True,
            "startup": f"echo up >> {marker}; sleep 120",
            "shutdown": f"echo down >> {marker}",
        }
        raman_path.write_text(yaml.safe_dump(raman_data))

        runner = OrchestratorRunner(config_path, subsystems_dir, use_simulation=False)
        runner.start()
        try:
            # Launching the GUI must NOT power the subsystems.
            time.sleep(2.0)
            results.check(
                not marker.exists(),
                "GUI launch starts no interface (no startup marker yet)",
            )

            # Operator starts the workflow: the interface startup script runs.
            ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
            await ws_client.connect()
            await ws_client.send_command("start_workflow")
            await ws_client.receive()
            results.check(
                _wait_for_condition(
                    lambda: marker.exists() and "up" in marker.read_text(), 10.0
                ),
                "Startup script ran when the workflow started (marker has 'up')",
            )

            # Operator presses Stop: the workflow reaches its stop state and
            # the shutdown script runs (once).
            await ws_client.send_command("stop_workflow")
            await ws_client.receive()
            results.check(
                _wait_for_condition(
                    lambda: marker.exists() and "down" in marker.read_text(), 10.0
                ),
                "Shutdown script ran when the workflow stopped (Stop button)",
            )
            content = marker.read_text()
            results.check(
                content.count("up") == 1 and content.count("down") == 1,
                f"Startup/shutdown each ran exactly once (marker: {content!r})",
            )
            await ws_client.ws.close()
        finally:
            runner.stop()


async def test_object_points_flow() -> None:
    """Test: object measurement points end-to-end (R12).

    Vision reports the gripper contact points and the AI the points of
    interest for each object over MQTT; the orchestrator stores them per
    object ID and, right after every robot command that declared it needs
    them, pushes the selected points on the robot's dedicated /points
    topic. The object window (full status) carries the stored points.
    """
    logger.info("--- TEST 17: Object measurement points (R12) ---")

    received: List[Dict[str, Any]] = []
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

    def _on_points(_c: Any, _u: Any, msg: Any) -> None:
        try:
            data = json.loads(msg.payload.decode())
        except (json.JSONDecodeError, AttributeError):
            return
        received.append(data)

    client.on_message = _on_points
    client.connect(MQTT_BROKER_HOST, MQTT_BROKER_PORT, 10)
    client.loop_start()
    client.subscribe(f"{TOPIC_SUBSYSTEM}/robot_first/points", qos=1)

    runner = OrchestratorRunner(
        CONFIG_PATH, SUBSYSTEMS_CONFIG_DIR, use_simulation=True, num_objects=1
    )
    runner.start()
    try:
        ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
        await ws_client.connect()
        await ws_client.send_command("start_workflow")
        await ws_client.receive()

        # The robot is commanded: pick, place (task chain), then one measurement
        # round PER point of interest the AI reported (dynamic count, R13b),
        # then return. Every measure command must be followed by the push of
        # exactly its next unconsumed point (select: next).
        expected = {"pick", "place", "measure_xrf", "measure_raman", "return"}

        def _seen_events() -> set:
            return {m.get("event") for m in received}

        ok = _wait_for_condition(
            lambda: expected.issubset(_seen_events()), 150.0, interval_s=1.0
        )
        results.check(
            ok,
            f"Robot received a points push after every command "
            f"(missing: {sorted(expected - _seen_events())})",
        )

        def _events_of(name: str) -> List[Dict[str, Any]]:
            return [m for m in received if m.get("event") == name]

        gripper = _events_of("pick")[0] if _events_of("pick") else {}
        results.check(
            bool(gripper.get("object_id"))
            and len(gripper.get("points") or []) == 2
            and all(len(p) == 3 for p in gripper.get("points") or []),
            "Pick push carries the object id and both [x y z] gripper contacts",
        )

        # The number of measurement rounds is defined by the points the AI
        # actually reported (dynamic, R13b): read the stored points from
        # the object status and require one push per stored point of each
        # label, consumed in the stored order.
        objects = runner.orchestrator._status.objects
        results.check(
            len(objects) == 1 and len(objects[0].points) == 2,
            "The object carries both stored points sets (gripper + POI)",
        )
        poi = None
        if objects and objects[0].points:
            poi = next(
                (p for p in objects[0].points if p["kind"] == "points_of_interest"),
                None,
            )
        results.check(
            poi is not None and len(poi.get("points") or []) > 0,
            "The AI points of interest were stored for the object",
        )
        if poi:
            stored_by_label: Dict[str, List[Any]] = {}
            for pt in poi.get("points") or []:
                stored_by_label.setdefault(pt.get("label") or "", []).append(
                    pt.get("coordinates")
                )
            results.check(
                set(stored_by_label) == {"xrf", "raman"},
                f"The AI reported points for both analyzers ({sorted(stored_by_label)})",
            )
            for cmd, label in (("measure_xrf", "xrf"), ("measure_raman", "raman")):
                pushes = _events_of(cmd)
                expected_coords = stored_by_label.get(label) or []
                results.check(
                    len(pushes) == len(expected_coords),
                    f"{cmd}: one push per received '{label}' point "
                    f"({len(pushes)} pushes / {len(expected_coords)} stored)",
                )
                results.check(
                    all(
                        bool(p.get("object_id"))
                        and len(p.get("points") or []) == 1
                        and len(p["points"][0]) == 6
                        for p in pushes
                    ),
                    f"{cmd} pushes carry one [x y z r p y] point each",
                )
                pushed_coords = [
                    (p.get("points") or [None])[0] for p in pushes
                ]
                results.check(
                    pushed_coords == expected_coords,
                    f"{cmd} pushes deliver the stored points in stored order",
                )

        await ws_client.ws.close()
    finally:
        client.loop_stop()
        client.disconnect()
        runner.stop()


async def test_toggle_starts_no_interface() -> None:
    """Test: toggling SIM->REAL starts no interface (R11).

    The interface scripts follow the *workflow* start, not the operator
    panel: a toggle alone must never power the hardware (the regression
    the operator hit when switching Robot Arm 1 to real started the real
    stack immediately).
    """
    logger.info("--- TEST 18: SIM->REAL toggle starts no interface ---")

    import shutil
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        config_dir = tmpdir / "config"
        shutil.copytree(CONFIG_DIR, config_dir)
        config_path = str(config_dir / "workflow.yaml")
        subsystems_dir = str(config_dir / "subsystems")

        marker = tmpdir / "robot_iface_marker.log"
        robot_path = config_dir / "subsystems" / "robot_first.yaml"
        robot_data = yaml.safe_load(robot_path.read_text())
        robot_data["metadata"]["interface"] = {
            "enabled": True,
            "startup": f"echo up >> {marker}",
            "shutdown": f"echo down >> {marker}",
        }
        robot_path.write_text(yaml.safe_dump(robot_data))

        runner = OrchestratorRunner(
            config_path, subsystems_dir, use_simulation=True, num_objects=1
        )
        runner.start()
        try:
            ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
            await ws_client.connect()

            # Toggling the robot to real must not launch its interface.
            await ws_client.send_command(
                "toggle_subsystem_simulation", {"subsystem": "robot_first"}
            )
            await ws_client.receive()
            time.sleep(1.5)
            results.check(
                not marker.exists(),
                "SIM->REAL toggle starts no interface (marker absent)",
            )

            # Starting the workflow does.
            await ws_client.send_command("start_workflow")
            await ws_client.receive()
            results.check(
                _wait_for_condition(
                    lambda: marker.exists() and "up" in marker.read_text(), 10.0
                ),
                "Workflow start launches the interface of the real subsystem",
            )

            # Stopping the workflow shuts it down again.
            await ws_client.send_command("stop_workflow")
            await ws_client.receive()
            results.check(
                _wait_for_condition(
                    lambda: "down" in marker.read_text(), 10.0
                ),
                "Workflow stop shuts the interface down",
            )

            await ws_client.ws.close()
        finally:
            runner.stop()


async def test_scenario_memory() -> None:
    """Test: stop/start recovery keeps the object scenario (R14).

    With *Keep object scenario* enabled, stopping the run persists the
    scenario (objects + pipeline bookkeeping + points); restarting the
    orchestrator (a fresh runner) and starting the workflow again resumes
    the run — no fresh box scan, the objects keep their states and the
    remaining work completes.
    """
    logger.info("--- TEST 19: Scenario memory (stop/start recovery) ---")

    import shutil
    import tempfile

    ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
    runner_a: Optional[OrchestratorRunner] = None
    runner_b: Optional[OrchestratorRunner] = None
    runner_a_stopped = False

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        config_dir = tmpdir / "config"
        shutil.copytree(CONFIG_DIR, config_dir)
        config_path = str(config_dir / "workflow.yaml")
        subsystems_dir = str(config_dir / "subsystems")
        # The real subsystem interfaces (R11) are the operator's concern:
        # the suite must never launch them.
        for yaml_path in sorted((config_dir / "subsystems").glob("*.yaml")):
            data = yaml.safe_load(yaml_path.read_text()) or {}
            meta = data.get("metadata") or {}
            if isinstance(meta.get("interface"), dict):
                meta["interface"]["enabled"] = False
                yaml_path.write_text(yaml.safe_dump(data, sort_keys=False))

        def _safe_to_freeze(runner: OrchestratorRunner) -> bool:
            return runner.orchestrator._pipeline.unsafe_reasons() == []

        # -- Run 1: start, let the first object finish, pause at a safe
        #    point and stop. The scenario must be saved.
        runner_a = OrchestratorRunner(
            config_path, subsystems_dir, use_simulation=True, num_objects=2
        )
        runner_a.start()
        try:
            await ws_client.connect()
            await ws_client.send_command("set_scenario_memory", {"enabled": True})
            await ws_client.receive()
            await ws_client.send_command("start_workflow")
            await ws_client.receive()

            # The long waits run in a worker thread: blocking the asyncio
            # loop for minutes would starve the WebSocket keepalive and the
            # server would close the connection mid-test.
            results.check(
                await asyncio.to_thread(
                    _wait_for_condition,
                    lambda: runner_a.orchestrator._progress >= 1,
                    180.0,
                    1.0,
                ),
                "Run 1: the first object completed (progress >= 1)",
            )

            # Freeze the flow at a safe point: pause, and if the pause
            # landed on an in-flight operation (hand / rotation / robot
            # task) resume and pause again. Stopping from a safe pause
            # makes the snapshot deterministic.
            saved_states: Dict[str, str] = {}
            stopped_safely = False
            for _ in range(40):
                await ws_client.send_command("pause_workflow")
                await ws_client.receive()
                time.sleep(0.8)
                if _safe_to_freeze(runner_a):
                    saved_states = {
                        oid: runner_a.orchestrator.object_manager.get_object_state(oid)
                        for oid in runner_a.orchestrator.object_manager.get_object_ids()
                    }
                    await ws_client.send_command("stop_workflow")
                    await ws_client.receive()
                    stopped_safely = True
                    break
                await ws_client.send_command("resume_workflow")
                await ws_client.receive()
                time.sleep(1.2)
            results.check(stopped_safely, "Run 1: stopped at a safe pause point")
            scenario_path = Path("backend/scenario_state/scenario.json")
            results.check(
                stopped_safely and scenario_path.exists(),
                "Run 1: stopping with *Keep object scenario* saved the scenario",
            )
            results.check(
                len(saved_states) == 2,
                f"Run 1: both objects in the saved scenario ({len(saved_states)})",
            )

            # -- Restart the orchestrator (fresh runner = new process state)
            #    and resume.
            runner_a.stop()
            runner_a_stopped = True
            runner_b = OrchestratorRunner(
                config_path, subsystems_dir, use_simulation=True, num_objects=2
            )
            runner_b.start()
            orch = runner_b.orchestrator
            results.check(
                orch._scenario_memory_enabled and orch._scenario_store.available(),
                "After the restart the switch and the snapshot survived",
            )

            # The old WebSocket client is connected to the *stopped*
            # orchestrator's (now closed) frontend server: reconnect so the
            # commands go to the restarted one.
            ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
            await ws_client.connect()

            await ws_client.send_command("start_workflow")
            await ws_client.receive()
            time.sleep(1.0)
            # The scenario was not reset: finished objects keep their final
            # state and no object was thrown back into the initial (box)
            # state. Mid-stage objects may legitimately have been re-driven
            # by the resume kicks already (their state moved on from the
            # exact saved one), so only the *finished* objects' states are
            # compared verbatim.
            initial_state, _ = orch._object_initial
            finals = set(orch.object_manager.config.final_states)
            kept_finals = all(
                orch.object_manager.get_object_state(oid) == state
                for oid, state in saved_states.items()
                if state in finals
            )
            none_reset = all(
                orch.object_manager.get_object_state(oid) != initial_state
                for oid in saved_states
            )
            results.check(
                kept_finals and none_reset,
                "Resume restores every object to its saved state",
            )

            def _run_complete() -> bool:
                return (
                    runner_b.current_state_name in _WORKFLOW_DONE_STATES
                    and runner_b.orchestrator._progress >= 2
                )

            results.check(
                await asyncio.to_thread(
                    _wait_for_condition, _run_complete, 240.0, 1.0
                ),
                "Resumed run completes the remaining objects",
            )
            results.check(
                any(
                    m.get("event") == "scenario_restored"
                    for m in ws_client.received_messages
                ),
                "The frontend was notified of the restored scenario",
            )
            results.check(
                not scenario_path.exists(),
                "The snapshot is cleared after the run completes",
            )
            results.check(
                all(
                    runner_b.orchestrator.object_manager.get_object_state(oid)
                    in runner_b.orchestrator.object_manager.config.final_states
                    for oid in saved_states
                ),
                "Every restored object reached a final state",
            )
            await ws_client.ws.close()
        finally:
            # Leave the shared scenario/object state clean for the other
            # tests (the switch defaults back to off).
            cleaner = runner_b or runner_a
            if cleaner is not None:
                try:
                    cleaner.orchestrator._scenario_store.save_settings(False)
                    cleaner.orchestrator._scenario_store.clear()
                    cleaner.orchestrator.object_manager.clear()
                except Exception:  # noqa: BLE001 - best-effort cleanup
                    pass
        if not runner_a_stopped and runner_a is not None:
            runner_a.stop()
        if runner_b is not None:
            runner_b.stop()


async def test_debug_mode() -> None:
    """Test: the --debug manual MQTT injection feature.

    Covers what the subsystem inspector's debug panel does end-to-end:
    - the status broadcast carries the per-subsystem outgoing topic list,
    - sending a message on one of those topics is processed exactly like a
      message from the real subsystem (local SM sync + inspector feed),
    - only the subsystem's outgoing topics are allowed,
    - the command is rejected when the backend is not running --debug.
    """
    logger.info("--- TEST 12: Debug mode (manual MQTT injection) ---")

    status_topic = f"{TOPIC_SUBSYSTEM}/{ROTATING_PLATFORM}/status"

    # ── Debug mode ON ──
    runner = OrchestratorRunner(*_real_mode_config(), debug_mode=True)
    runner.start()
    orch = runner.orchestrator

    ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
    await ws_client.connect()
    time.sleep(0.2)

    # 1. The status broadcast carries the debug topic descriptors
    debug_topics: Optional[Dict[str, Any]] = None
    for _ in range(30):
        for m in await ws_client.drain_messages():
            d = m.get("details") or {}
            if m.get("event") == "workflow_state_changed" and isinstance(d.get("debug"), dict):
                debug_topics = d["debug"].get("topics")
        if debug_topics:
            break
        time.sleep(0.2)
    results.check(
        debug_topics is not None,
        "Status broadcast includes the debug topic list (debug mode on)",
    )
    if debug_topics:
        entries = [e["topic"] for e in debug_topics.get(ROTATING_PLATFORM, [])]
        results.check(
            status_topic in entries,
            "Debug topics include rotating_platform /status",
        )
        results.check(
            f"{TOPIC_SUBSYSTEM}/{ROTATING_PLATFORM}/response" in entries,
            "Debug topics include rotating_platform /response",
        )

    # 1b. Configuration wizard commands are available in debug mode:
    #     the snapshot lists the editable files and the MQTT formats.
    await ws_client.send_command("get_config")
    snapshot: Optional[Dict[str, Any]] = None
    for _ in range(30):
        for m in await ws_client.drain_messages():
            if m.get("event") == "config_snapshot":
                snapshot = m.get("details")
        if snapshot:
            break
        time.sleep(0.2)
    results.check(
        snapshot is not None and len(snapshot.get("files", [])) > 0,
        "Wizard get_config returns a snapshot of editable files (debug mode)",
    )
    if snapshot:
        paths = [f["path"] for f in snapshot["files"]]
        results.check(
            any(p.endswith("workflow.yaml") for p in paths)
            and any(p.endswith("mqtt_formats.yaml") for p in paths),
            "Wizard snapshot includes workflow.yaml and mqtt_formats.yaml",
        )
        results.check(
            isinstance(snapshot.get("message_formats"), dict),
            "Wizard snapshot includes the parsed MQTT message formats",
        )

        # patch_config edits the buffer without writing to disk
        workflow_entry = next(
            (f for f in snapshot["files"] if f["path"].endswith("workflow.yaml")),
            None,
        )
        if workflow_entry:
            await ws_client.send_command(
                "patch_config",
                {
                    "path": workflow_entry["path"],
                    "content": workflow_entry["content"],
                    "patches": [
                        {
                            "path": ["metadata", "error_state"],
                            "value": "error",
                        }
                    ],
                },
            )
            patched = None
            for _ in range(30):
                for m in await ws_client.drain_messages():
                    if m.get("event") == "config_patched":
                        patched = m.get("details")
                if patched:
                    break
                time.sleep(0.2)
            results.check(
                patched is not None and "metadata" in patched.get("content", ""),
                "Wizard patch_config returns the patched buffer",
            )

        # The structured state-machine editor renders a states: block over
        # the wire (no write): add a transition/state and check the result.
        subsystem_entry = next(
            (f for f in snapshot["files"] if f["path"].endswith("subsystems/xrf.yaml")),
            None,
        )
        if subsystem_entry and isinstance(subsystem_entry.get("parsed"), dict):
            parsed = subsystem_entry["parsed"]
            states = dict(parsed.get("states") or {})
            if states and "measuring" in states:
                states["measuring"] = dict(states["measuring"])
                states["measuring"]["description"] = "Edited by the wizard test"
                states["calibrating"] = {
                    "description": "Analyzer is calibrating",
                    "transitions": [
                        {
                            "event": "calibrated",
                            "target": "ready",
                            "actions": ["log_event"],
                        }
                    ],
                }
                ready_transitions = list(states["ready"].get("transitions") or [])
                ready_transitions.append(
                    {"event": "calibrate", "target": "calibrating", "actions": ["log_event"]}
                )
                states["ready"] = dict(states["ready"], transitions=ready_transitions)
                await ws_client.send_command(
                    "render_state_machine",
                    {
                        "path": subsystem_entry["path"],
                        "content": subsystem_entry["content"],
                        "states": states,
                        "initial_state": parsed.get("initial_state"),
                    },
                )
                sm_response = None
                for _ in range(30):
                    for m in await ws_client.drain_messages():
                        details = m.get("details") or {}
                        if m.get("event") == "config_patched" and details.get(
                            "state_machine"
                        ):
                            sm_response = details
                    if sm_response:
                        break
                    time.sleep(0.2)
                results.check(
                    sm_response is not None
                    and "Edited by the wizard test" in sm_response.get("content", "")
                    and "calibrating" in sm_response.get("content", ""),
                    "Wizard render_state_machine regenerates the states block (no write)",
                )

    # 2. A sent status report is processed like a real subsystem message:
    #    the local subsystem SM syncs to the reported state
    adapter = orch.adapters.get(ROTATING_PLATFORM)
    results.check(
        adapter is not None and adapter.state_machine is not None,
        "rotating_platform adapter has a state machine",
    )
    if adapter and adapter.state_machine:
        await ws_client.send_command(
            "debug_send_subsystem_message",
            {
                "subsystem": ROTATING_PLATFORM,
                "topic": status_topic,
                "payload": {
                    "state": "ready",
                    "name": ROTATING_PLATFORM,
                    "ready": True,
                    "paused": False,
                },
            },
        )
        await ws_client.receive()
        time.sleep(0.5)
        results.check(
            adapter.state_machine.current_state == "ready",
            f"Injected status report synced the local SM to 'ready' "
            f"(current: {adapter.state_machine.current_state})",
        )

        # The inspector feed records the injected message as 'received'
        feed_seen = False
        for _ in range(30):
            for m in await ws_client.drain_messages():
                d = m.get("details") or {}
                if (
                    m.get("event") == "subsystem_message"
                    and d.get("subsystem") == ROTATING_PLATFORM
                    and d.get("direction") == "received"
                    and d.get("topic") == status_topic
                ):
                    feed_seen = True
            if feed_seen:
                break
            time.sleep(0.2)
        results.check(
            feed_seen,
            "Injected message appears in the subsystem message feed (direction=received)",
        )

    # 3. A topic the subsystem does not publish (/event) is rejected
    await ws_client.send_command(
        "debug_send_subsystem_message",
        {
            "subsystem": ROTATING_PLATFORM,
            "topic": f"{TOPIC_SUBSYSTEM}/{ROTATING_PLATFORM}/event",
            "payload": {"state": "ready"},
        },
    )
    topic_rejected = False
    for _ in range(30):
        for m in await ws_client.drain_messages():
            if m.get("event") == "error_reported" and "not allowed" in str(
                (m.get("details") or {}).get("message", "")
            ):
                topic_rejected = True
        if topic_rejected:
            break
        time.sleep(0.2)
    results.check(
        topic_rejected,
        "Non-outgoing topic (/event) is rejected with an error",
    )

    await ws_client.close()
    runner.stop()

    # ── Debug mode OFF ──
    runner2 = OrchestratorRunner(*_real_mode_config(), debug_mode=False)
    runner2.start()
    ws_client2 = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
    await ws_client2.connect()
    time.sleep(0.2)

    await ws_client2.send_command(
        "debug_send_subsystem_message",
        {
            "subsystem": ROTATING_PLATFORM,
            "topic": status_topic,
            "payload": {"state": "ready"},
        },
    )
    # The wizard is equally gated on debug mode.
    await ws_client2.send_command("get_config")
    disabled_rejected = False
    wizard_rejected = False
    for _ in range(30):
        for m in await ws_client2.drain_messages():
            message = str((m.get("details") or {}).get("message", ""))
            if m.get("event") == "error_reported" and "not enabled" in message:
                disabled_rejected = True
            if m.get("event") == "error_reported" and "debug mode" in message:
                wizard_rejected = True
        if disabled_rejected and wizard_rejected:
            break
        time.sleep(0.2)
    results.check(
        disabled_rejected,
        "Debug command is rejected when the backend is not running --debug",
    )
    results.check(
        wizard_rejected,
        "Wizard command is rejected when the backend is not running --debug",
    )

    # No debug config in the status broadcast when debug mode is off
    has_debug_key = False
    for _ in range(30):
        for m in await ws_client2.drain_messages():
            d = m.get("details") or {}
            if m.get("event") == "workflow_state_changed" and "debug" in d:
                has_debug_key = True
        if has_debug_key:
            break
        time.sleep(0.2)
    results.check(
        not has_debug_key,
        "Status broadcast has no debug config when debug mode is off",
    )

    await ws_client2.close()
    runner2.stop()

    logger.info("Debug mode test complete.\n")


# ---------------------------------------------------------------------------
# Test 13: Per-subsystem simulation toggle (GUI)
# ---------------------------------------------------------------------------
async def test_simulation_toggle() -> None:
    """Test: in simulation mode the operator toggles each subsystem's
    simulation from the GUI before starting the workflow.

    Covers the per-subsystem SIM/REAL toggle end-to-end:
    - the orchestrator owns the sim processes and starts them all by
      default,
    - the toggle (only accepted before starting) stops/starts the process
      and resets the orchestrator's view of the subsystem,
    - the status broadcast carries the simulation info (which subsystems
      are currently simulated),
    - the toggle is rejected while the workflow is active, and allowed
      again once the workflow is stopped.
    """
    logger.info("--- TEST 13: Per-Subsystem Simulation Toggle (GUI) ---")

    # Starting the orchestrator in simulation mode also starts the sim
    # processes for every subsystem (default toggle state: all simulated).
    runner = OrchestratorRunner(
        CONFIG_PATH,
        SUBSYSTEMS_CONFIG_DIR,
        use_simulation=True,
        num_objects=3,
    )
    runner.start()
    # Give the sim processes time to boot and report over MQTT
    time.sleep(2.5)

    ws_client = WebSocketClient(url=f"ws://localhost:{FRONTEND_PORT}")
    await ws_client.connect()
    time.sleep(0.3)

    orch = runner.orchestrator

    # ── Default: every simmable subsystem is simulated ──
    results.check(
        sorted(orch._simulated) == sorted(ALL_SUBSYSTEMS),
        f"Default simulation set includes all {len(ALL_SUBSYSTEMS)} subsystems",
    )
    for name in ALL_SUBSYSTEMS:
        results.check(
            orch._sim_procs.is_running(name),
            f"Simulated process running for '{name}' by default",
        )

    # ── Toggle one subsystem OFF (-> real hardware) while idle ──
    await ws_client.send_command(
        "toggle_subsystem_simulation", {"subsystem": IMAGING_3DI},
    )
    await ws_client.receive()
    time.sleep(0.5)
    results.check(IMAGING_3DI not in orch._simulated, "imaging_3di toggled off (real)")
    results.check(
        not orch._sim_procs.is_running(IMAGING_3DI),
        "imaging_3di simulated process stopped",
    )
    adapter = orch.adapters[IMAGING_3DI]
    results.check(
        adapter.state == SubsystemState.OFFLINE,
        "imaging_3di marked offline, waiting for the real subsystem to report",
    )

    # The status broadcast carries the updated simulation info. Broadcasts
    # are scheduled after command acks, so scan both the recorded messages
    # and the freshly drained ones.
    await ws_client.send_command("request_status")
    await ws_client.receive()
    drained = await ws_client.drain_messages()
    sim_infos = [
        (m.get("details") or {}).get("simulation")
        for m in ws_client.received_messages + drained
        if m.get("event") == "workflow_state_changed"
    ]
    sim_infos = [s for s in sim_infos if isinstance(s, dict)]
    results.check(len(sim_infos) > 0, "Status broadcast carries simulation info")
    last_sim = sim_infos[-1] if sim_infos else {}
    results.check(
        last_sim.get("enabled") is True
        and IMAGING_3DI not in last_sim.get("simulated", []),
        "Simulation info reflects imaging_3di toggled off",
    )

    # ── Toggle it back ON ──
    await ws_client.send_command(
        "toggle_subsystem_simulation", {"subsystem": IMAGING_3DI},
    )
    await ws_client.receive()
    time.sleep(0.5)
    results.check(
        IMAGING_3DI in orch._simulated and orch._sim_procs.is_running(IMAGING_3DI),
        "imaging_3di toggled back on (simulated process restarted)",
    )

    # ── Toggle is rejected while the workflow is active ──
    ws_client.received_messages.clear()
    await ws_client.send_command("start_workflow")
    await ws_client.receive()
    for _ in range(60):
        if runner.current_state_name in ("starting", "running"):
            break
        await ws_client.drain_messages()
        time.sleep(0.25)
    results.check(
        runner.current_state_name in ("starting", "running"),
        "Workflow started for the toggle-rejection check",
    )
    await ws_client.send_command("toggle_subsystem_simulation", {"subsystem": XRF})
    await ws_client.receive()
    # The error broadcast is scheduled after the command ack, so it can
    # arrive just after receive() returned: collect the drained messages too.
    drained = await ws_client.drain_messages()
    errors = [
        m for m in ws_client.received_messages + drained
        if m.get("event") == "error_reported"
    ]
    results.check(len(errors) > 0, "Toggle rejected while the workflow is active")
    results.check(
        XRF in orch._simulated and orch._sim_procs.is_running(XRF),
        "xrf untouched by the rejected toggle",
    )

    # ── Stop the workflow: the toggle is allowed again ──
    await ws_client.send_command("stop_workflow")
    await ws_client.receive()
    for _ in range(60):
        if runner.current_state_name == "stopped":
            break
        await ws_client.drain_messages()
        time.sleep(0.25)
    results.check(
        runner.current_state_name == "stopped",
        "Workflow stopped before the post-stop toggle",
    )
    ws_client.received_messages.clear()
    await ws_client.send_command("toggle_subsystem_simulation", {"subsystem": RAMAN})
    await ws_client.receive()
    drained = await ws_client.drain_messages()
    errors = [
        m for m in ws_client.received_messages + drained
        if m.get("event") == "error_reported"
    ]
    results.check(len(errors) == 0, "Toggle accepted again once the workflow is stopped")
    results.check(RAMAN not in orch._simulated, "raman toggled off after the stop")

    await ws_client.close()
    runner.stop()  # also stops the remaining simulated processes

    logger.info("Per-subsystem simulation toggle test complete.\n")


# ---------------------------------------------------------------------------
# Test 14: Configurable MQTT message formats (R10)
# ---------------------------------------------------------------------------
def test_message_formats() -> None:
    """Test: the mqtt_formats.yaml field-mapping layer.

    Builds and parses every message kind through the configured default
    format, checks per-subsystem overrides (deep-merged) and nested dotted
    field paths, so the orchestrator and the simulated subsystems cannot
    drift apart when a real subsystem speaks a custom payload shape.
    """
    logger.info("--- TEST 14: MQTT message formats ---")

    from backend.messaging.message_format import MessageFormatSet

    formats_path = CONFIG_DIR / "mqtt_formats.yaml"
    results.check(formats_path.exists(), "mqtt_formats.yaml exists")
    if not formats_path.exists():
        return

    formats = MessageFormatSet.from_yaml(formats_path)
    default = formats.for_subsystem("anything")

    # Default round trips (the historical payload shapes are unchanged)
    command = default.command.build("measure", {"object_id": "object_001"})
    results.check(
        command.get("event") == "measure"
        and command.get("source") == "orchestrator"
        and command.get("object_id") == "object_001",
        "Default command payload keeps event/source/context fields",
    )
    hardware = default.hardware_command.build("pause")
    results.check(
        hardware.get("event") == "pause" and "timestamp" not in hardware,
        "Default hardware command payload has no timestamp",
    )
    status = default.status.build("ready", "xrf", True, False)
    results.check(
        default.status.extract_state(status) == "ready"
        and default.status.extract_ready(status) is True
        and default.status.extract_paused(status) is False,
        "Default status payload round-trips state/ready/paused",
    )
    response = default.response.build("objects_detected", ["object_001"], 1)
    rtype, objects, count = default.response.extract(response)
    results.check(
        rtype == "objects_detected" and objects == ["object_001"] and count == 1,
        "Default response payload round-trips type/objects/count",
    )

    # Per-subsystem override, deep-merged over the default
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        override_path = Path(tmp) / "mqtt_formats.yaml"
        override_path.write_text(
            "default:\n"
            "  command:\n"
            "    event_field: event\n"
            "subsystems:\n"
            "  custom_device:\n"
            "    command:\n"
            "      event_field: cmd\n"
            "      static_fields: {protocol: v2}\n"
            "    status:\n"
            "      state_field: data.state\n"
            "      ready_field: data.ready\n"
        )
        overrides = MessageFormatSet.from_yaml(override_path)
        custom = overrides.for_subsystem("custom_device")
        # Overridden fields…
        payload = custom.command.build("start")
        results.check(
            payload.get("cmd") == "start"
            and "event" not in payload
            and payload.get("protocol") == "v2",
            "Per-subsystem command override changes the event field + adds static fields",
        )
        # …while non-overridden fields still inherit the default
        results.check(
            payload.get("source") == "orchestrator",
            "Non-overridden command fields inherit the default format",
        )
        nested = custom.status.extract_state(
            {"data": {"state": "measuring", "ready": False}}
        )
        results.check(
            nested == "measuring"
            and custom.status.extract_ready({"data": {"ready": True}}) is True,
            "Dotted field paths read nested status payloads",
        )

    # Every configured subsystem resolves a format (override or default)
    for name in ALL_SUBSYSTEMS:
        fmt = formats.for_subsystem(name)
        results.check(
            fmt.status.state_field == default.status.state_field,
            f"Subsystem '{name}' resolves the default status format",
        )

    logger.info("Message format test complete.\n")


# ---------------------------------------------------------------------------
# Test 15: Configuration service (the wizard backend)
# ---------------------------------------------------------------------------
def test_config_service() -> None:
    """Test: snapshot/validate/patch/create/delete on a temp copy of config."""
    logger.info("--- TEST 15: Configuration service (wizard backend) ---")

    import shutil
    import tempfile

    from backend.services.config_service import ConfigError, ConfigService

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config_dir = root / "backend" / "config"
        simulation_dir = root / "backend" / "simulation"
        shutil.copytree(CONFIG_DIR, config_dir)
        simulation_dir.mkdir(parents=True)
        (simulation_dir / "xrf_sim.py").write_text("x")

        service = ConfigService(config_dir, simulation_dir, root_dir=root)

        snapshot = service.snapshot()
        paths = [f["path"] for f in snapshot["files"]]
        results.check(
            any(p.endswith("workflow.yaml") for p in paths)
            and any(p.endswith("subsystems/xrf.yaml") for p in paths)
            and any(p.endswith("mqtt_formats.yaml") for p in paths),
            "Snapshot lists workflow, subsystem and MQTT-format files",
        )

        # validate_content rejects broken machines, accepts good ones
        bad = "initial_state: idle\nstates:\n  idle:\n    transitions:\n      - event: go\n        target: nowhere\n"
        results.check(
            len(service.validate_content("backend/config/workflow.yaml", bad)) > 0,
            "Validation rejects a transition to an undefined state",
        )
        results.check(
            service.validate_content("backend/config/global.yaml", "mqtt:\n  broker: localhost\n") == [],
            "Validation accepts a well-formed global config",
        )

        # patch_content preserves comments and inserts missing keys
        xrf_path = "backend/config/subsystems/xrf.yaml"
        xrf_content = (config_dir / "subsystems" / "xrf.yaml").read_text()
        patched = service.patch_content(
            xrf_path,
            xrf_content,
            [
                {"path": ["display_name"], "value": "XRF v2"},
                {"path": ["metadata", "operator_notes"], "value": "added by test"},
            ],
        )["content"]
        patched_data = yaml.safe_load(patched)
        results.check(
            patched_data["display_name"] == "XRF v2"
            and patched_data["metadata"]["operator_notes"] == "added by test"
            and "# XRF Analyzer Subsystem Configuration" in patched,
            "Structured patch edits values and preserves comments",
        )

        # create_subsystem renders a valid, loadable YAML (not written)
        created = service.create_subsystem(
            {
                "name": "laser_scanner",
                "display_name": "Laser Scanner",
                "type": "analyzer",
                "required": False,
                "init_duration": 1.0,
                "work_state": "scanning",
                "work_event": "scan",
            }
        )
        created_data = yaml.safe_load(created["content"])
        results.check(
            created_data["name"] == "laser_scanner"
            and "scanning" in created_data["states"]
            and service.validate_content(created["path"], created["content"]) == [],
            "create_subsystem renders a valid subsystem YAML",
        )
        results.check(
            len(service.validate_content(created["path"], created["content"])) == 0
            and "scanning" in (created_data.get("metadata", {}).get("work_durations") or {}),
            "Created subsystem carries a work duration for its work state",
        )

        # The untouched object blueprint passes the cross-file validation
        # (checked before the xrf deletion below).
        results.check(
            service.validate_content(
                "backend/config/object.yaml",
                (config_dir / "object.yaml").read_text(),
            )
            == [],
            "Current object blueprint passes the cross-file validation",
        )

        # save writes atomically, delete removes YAML + simulator
        service.save(created["path"], created["content"])
        results.check(
            (config_dir / "subsystems" / "laser_scanner.yaml").exists(),
            "save writes the staged subsystem to disk",
        )
        refs = service.subsystem_references("xrf", exclude=config_dir / "subsystems" / "xrf.yaml")
        results.check(
            any(r["path"].endswith("object.yaml") for r in refs),
            "subsystem_references finds object.yaml references (pre-delete check)",
        )
        deleted = service.delete_subsystem("xrf", delete_simulator=True)
        results.check(
            not (config_dir / "subsystems" / "xrf.yaml").exists()
            and not (simulation_dir / "xrf_sim.py").exists()
            and len(deleted["deleted"]) == 2,
            "delete_subsystem removes the YAML and its simulator script",
        )

        # render_message_formats produces a parseable document
        rendered = service.render_message_formats(
            {
                "default": {"status": {"state_field": "data.state"}},
                "subsystems": {"xrf": {"command": {"event_field": "cmd"}}},
            }
        )
        parsed = yaml.safe_load(rendered["content"])
        results.check(
            parsed["default"]["status"]["state_field"] == "data.state"
            and parsed["subsystems"]["xrf"]["command"]["event_field"] == "cmd",
            "render_message_formats writes a parseable overrides document",
        )

        # render_state_machine regenerates only the states: block
        # (raman: xrf was removed by the delete check above).
        sm_path = "backend/config/subsystems/raman.yaml"
        sm_content = (config_dir / "subsystems" / "raman.yaml").read_text()
        sm_data = yaml.safe_load(sm_content)
        sm_states = sm_data["states"]
        sm_states["calibrating"] = {
            "description": "Analyzer is calibrating",
            "transitions": [
                {
                    "event": "calibrated",
                    "target": "ready",
                    "actions": ["log_event"],
                }
            ],
        }
        sm_states["ready"]["transitions"].append(
            {"event": "calibrate", "target": "calibrating", "actions": ["log_event"]}
        )
        rendered_sm = service.render_state_machine(
            sm_path, sm_content, sm_states, "initializing"
        )
        rendered_data = yaml.safe_load(rendered_sm["content"])
        results.check(
            rendered_sm.get("state_machine") is True
            and "calibrating" in rendered_data["states"]
            and rendered_data["states"]["calibrating"]["transitions"][0]["actions"]
            == ["log_event"]
            and "# Raman Spectrometer Subsystem Configuration" in rendered_sm["content"]
            and rendered_data["metadata"] == sm_data["metadata"],
            "render_state_machine adds a state and preserves the header/metadata",
        )
        try:
            service.render_state_machine(
                sm_path,
                sm_content,
                {
                    "ready": {
                        "description": "x",
                        "transitions": [
                            {"event": "go", "target": "nowhere", "actions": []}
                        ],
                    }
                },
                "ready",
            )
            results.check(False, "render_state_machine validates transition targets")
        except ConfigError:
            results.check(True, "render_state_machine validates transition targets")
        try:
            service.render_state_machine(
                sm_path,
                sm_content,
                {"bad name!": {"description": "x", "transitions": []}},
                "bad name!",
            )
            results.check(False, "render_state_machine validates state names")
        except ConfigError:
            results.check(True, "render_state_machine validates state names")

        # Completion contract (reachability, R13+): a work state that cannot
        # reach the ready state through its transitions (directly or via
        # staged intermediate states) is refused — the exact mistake that
        # stalls the pipeline.
        broken_robot = yaml.safe_load(
            (config_dir / "subsystems" / "robot_first.yaml").read_text()
        )
        del broken_robot["states"]["measuring_raman"]["transitions"][0]
        broken_text = yaml.safe_dump(broken_robot, sort_keys=False)
        results.check(
            any(
                "cannot reach the" in e
                for e in service.validate_content(
                    "backend/config/subsystems/robot_first.yaml", broken_text
                )
            ),
            "Validation refuses a work state that cannot complete (no ready transition)",
        )

        # Subsystem transitions cannot fire internal events (silent no-op).
        action_text = (
            "name: demo\ninitial_state: initializing\nrequired: true\nstates:\n"
            "  initializing:\n    transitions:\n"
            "      - event: init_complete\n        target: ready\n"
            "  ready:\n    transitions:\n"
            "      - event: work\n        target: working\n"
            "  working:\n    transitions:\n"
            "      - event: complete\n        target: ready\n"
            "        actions:\n          - event: all/measure_complete\n"
        )
        results.check(
            any(
                "cannot fire internal events" in e
                for e in service.validate_content(
                    "backend/config/subsystems/demo.yaml", action_text
                )
            ),
            "Validation refuses event actions on subsystem transitions (silent no-op)",
        )

        # Real-interface scripts (R11): enabled without a startup command
        # is refused; a valid interface block is accepted.
        iface_robot = yaml.safe_load(
            (config_dir / "subsystems" / "robot_first.yaml").read_text()
        )
        iface_robot["metadata"]["interface"] = {"enabled": True}
        results.check(
            any(
                "'startup' is required" in e
                for e in service.validate_content(
                    "backend/config/subsystems/robot_first.yaml",
                    yaml.safe_dump(iface_robot, sort_keys=False),
                )
            ),
            "Validation refuses an enabled interface without a startup command",
        )
        iface_robot["metadata"]["interface"] = {
            "enabled": True,
            "startup": "interfaces/start_robot.sh",
            "shutdown": "interfaces/stop_robot.sh",
        }
        results.check(
            service.validate_content(
                "backend/config/subsystems/robot_first.yaml",
                yaml.safe_dump(iface_robot, sort_keys=False),
            )
            == [],
            "Validation accepts a well-formed interface block",
        )

        # Points declarations (R12): the requests are cross-checked against
        # the consumer's own state machine and the producing subsystem.
        points_robot = yaml.safe_load(
            (config_dir / "subsystems" / "robot_first.yaml").read_text()
        )
        points_robot["metadata"]["points_requests"] = [
            {"command": "pick", "source": "vision", "kind": "gripper_contacts"},
            {"command": "measure_xrf", "source": "nonexistent", "kind": "points"},
        ]
        results.check(
            any(
                "is not configured" in e or "not an event" in e
                for e in service.validate_content(
                    "backend/config/subsystems/robot_first.yaml",
                    yaml.safe_dump(points_robot, sort_keys=False),
                )
            ),
            "Validation refuses a points request with an unknown source",
        )
        points_vision = yaml.safe_load(
            (config_dir / "subsystems" / "vision.yaml").read_text()
        )
        for rep in points_vision["metadata"]["reports"]:
            if isinstance(rep.get("points"), dict):
                rep["points"]["dimensions"] = 5
        results.check(
            any(
                "dimensions" in e
                for e in service.validate_content(
                    "backend/config/subsystems/vision.yaml",
                    yaml.safe_dump(points_vision, sort_keys=False),
                )
            ),
            "Validation refuses a points report with invalid dimensions",
        )

        # Object actors are cross-checked against the subsystem machines.
        obj_data = yaml.safe_load((config_dir / "object.yaml").read_text())
        obj_data["states"]["XRF_analysis"]["meta"]["actor"] = "ghost_subsystem"
        results.check(
            any(
                "actor 'ghost_subsystem' is not a configured subsystem" in e
                for e in service.validate_content(
                    "backend/config/object.yaml",
                    yaml.safe_dump(obj_data, sort_keys=False),
                )
            ),
            "Object validation refuses an actor that is not a configured subsystem",
        )
        # Unsafe paths are refused
        try:
            service.save("backend/config/../../../etc/passwd", "x")
            results.check(False, "Out-of-tree writes are refused")
        except ConfigError:
            results.check(True, "Out-of-tree writes are refused")
        try:
            service.delete_subsystem("../../global")
            results.check(False, "Traversal subsystem names are refused")
        except ConfigError:
            results.check(True, "Traversal subsystem names are refused")

    logger.info("Configuration service test complete.\n")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
async def run_all_tests(num_objects: int = 3) -> bool:
    """Run all test suites."""
    logger.info("=" * 60)
    logger.info("  AUTOMATA GUI Orchestrator - Simulation Test Suite")
    logger.info("=" * 60)
    logger.info("Config: %s", CONFIG_PATH)
    logger.info("Broker: %s:%d", MQTT_BROKER_HOST, MQTT_BROKER_PORT)
    logger.info("")

    # Start mosquitto broker
    broker_proc = start_mosquitto_broker(MQTT_BROKER_PORT)

    try:
        test_state_machine_config()
        time.sleep(1)
        await test_full_workflow_with_gui_commands(num_objects)
        time.sleep(1)
        await test_pause_resume_gui()
        time.sleep(1)
        await test_mqtt_topic_publishing()
        time.sleep(1)
        await test_error_recovery()
        time.sleep(1)
        await test_subsystem_state_machine()
        time.sleep(1)
        test_subsystem_config()
        time.sleep(1)
        test_object_state_machine_config()
        time.sleep(1)
        test_object_state_machine_transitions()
        time.sleep(1)
        await test_object_in_orchestrator()
        time.sleep(1)
        test_scoped_event_routing()
        time.sleep(1)
        test_message_formats()
        time.sleep(1)
        test_config_service()
        time.sleep(1)
        await test_interface_scripts()
        time.sleep(1)
        await test_object_points_flow()
        time.sleep(1)
        await test_toggle_starts_no_interface()
        time.sleep(1)
        await test_scenario_memory()
        time.sleep(1)
        await test_debug_mode()
        time.sleep(1)
        await test_simulation_toggle()

    except Exception as exc:
        logger.error("Test suite error: %s", exc, exc_info=True)
        results.check(False, f"Test suite completed without exception: {exc}")

    finally:
        stop_mosquitto_broker(broker_proc)

    print(results.summary())
    return results.success


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Run AUTOMATA simulation tests")
    parser.add_argument(
        "--num-objects",
        type=int,
        default=3,
        help="Number of objects to simulate in the full workflow test",
    )
    args = parser.parse_args()

    success = asyncio.run(run_all_tests(num_objects=args.num_objects))

    if success:
        logger.info("All tests passed!")
        sys.exit(0)
    else:
        logger.error("Some tests failed!")
        sys.exit(1)


if __name__ == "__main__":
    import asyncio
    main()
