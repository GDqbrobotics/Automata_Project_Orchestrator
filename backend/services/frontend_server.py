"""Simple HTTP + WebSocket server for frontend communication."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import websockets
from websockets.asyncio.server import ServerConnection
from websockets.datastructures import Headers
from websockets.http11 import Response

from backend.domain.models import (
    BackendEvent,
    EventPayload,
    WorkflowCommand,
    WorkflowStatus,
)

logger = logging.getLogger(__name__)


class FrontendServer:
    """
    WebSocket server that bridges operator commands to the orchestrator
    and pushes workflow state changes back to the frontend.

    This is a convenience layer – it does not contain any business logic.
    """

    def __init__(self, host: str = "0.0.0.0", port: int = 8080) -> None:
        self.host = host
        self.port = port
        self._connected_clients: set = set()
        self._command_handlers: Dict[WorkflowCommand, Any] = {}
        self._status_callback: Optional[Callable] = None
        self._subsystem_config: Optional[List[Dict[str, Any]]] = None
        self._lock = asyncio.Lock()
        self._broadcast_lock = threading.Lock()
        self._server: Optional[websockets.Server] = None
        self._event_loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._shutdown_event = threading.Event()
        # Startup handshake between start() and the server thread: the
        # thread signals that the bind attempt finished (success or error)
        # so a failed bind is surfaced loudly instead of dying silently.
        self._startup_done: Optional[threading.Event] = None
        self._start_error: Optional[Exception] = None
        self._workflow_display_config: Dict[str, Any] | None = None
        # State machine graph definitions (subsystem + object) sent with
        # every status broadcast, so the frontend can render them.
        self._state_machine_defs: Dict[str, Any] | None = None
        # Debug topic descriptors (subsystem -> outgoing MQTT topics with
        # default payloads), broadcast with status when the orchestrator
        # runs with --debug (user-driven MQTT injection in the inspector).
        self._debug_topics: Optional[Dict[str, List[Dict[str, Any]]]] = None
        # Simulation info (enabled + which subsystems are simulated),
        # broadcast with status when the orchestrator runs with
        # --simulation (per-subsystem SIM/REAL toggle on the cards).
        self._simulation_info: Optional[Dict[str, Any]] = None
        # Last full-status payload, replayed to newly connected clients so a
        # (re)connecting UI immediately gets state + SM definitions.
        self._last_status_payload: Dict[str, Any] | None = None

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------
    def set_command_handler(
        self,
        command: WorkflowCommand,
        handler: callable,
    ) -> None:
        """Register a handler for a workflow command."""
        self._command_handlers[command] = handler

    def set_status_callback(self, callback: Callable) -> None:
        """Register callback to fetch current WorkflowStatus."""
        self._status_callback = callback

    # ------------------------------------------------------------------
    # WebSocket handler
    # ------------------------------------------------------------------
    async def _ws_handler(self, websocket: ServerConnection) -> None:
        async with self._lock:
            self._connected_clients.add(websocket)
        logger.info("Frontend client connected (total: %d)", len(self._connected_clients))

        # Replay the current full status (workflow state, subsystems,
        # objects and state machine definitions) so a fresh/reconnecting
        # client does not have to wait for the next state change or press
        # Refresh. Prefer a fresh broadcast over the cached payload: the
        # cache only updates on full-status broadcasts, so a client joining
        # in between would otherwise see stale subsystem states (e.g. the
        # 'initializing' state from startup).
        if self._status_callback is not None:
            try:
                # Sends to all clients, including the one just connected.
                self.broadcast_with_display_config(self._status_callback())
            except Exception:
                logger.exception(
                    "Fresh status replay failed, falling back to cache"
                )
                await self._replay_cached_status(websocket)
        else:
            await self._replay_cached_status(websocket)

        try:
            async for raw in websocket:
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    await websocket.send(
                        json.dumps({"error": "Invalid JSON", "raw": raw})
                    )
                    continue

                cmd = data.get("command") or data.get("type")
                if cmd:
                    # Try to find the handler - check both member members and values
                    handler = None
                    for member in WorkflowCommand:
                        if member.value == cmd or member.name == cmd:
                            handler = self._command_handlers.get(member.value)
                            break
                    
                    if handler:
                        if asyncio.iscoroutinefunction(handler):
                            await handler(data)
                        else:
                            handler(data)
                    else:
                        logger.warning("No handler registered for command: %s", cmd)
                else:
                    logger.warning("Unrecognized message: %s", data)

                # Echo back a received-acknowledgement
                await websocket.send(json.dumps({"type": "ack", "received": True}))

        except websockets.ConnectionClosed:
            logger.info("Frontend client disconnected")
        except Exception as exc:
            logger.error("WebSocket handler error: %s", exc)
        finally:
            async with self._lock:
                self._connected_clients.discard(websocket)

    async def _handle_vision_image_request(self, request) -> "Response":
        """Handle an HTTP request for a vision capture image.

        Expected path: /api/vision-image/{object_id} — serves the JPEG the
        real vision system wrote into its captures directory, so the
        object cards can show the actual capture without a second server.
        """
        object_id = request.path[len('/api/vision-image/'):]
        if not object_id or '/' in object_id:
            return Response(400, 'Bad Request', Headers(), b'Invalid object_id')

        captures_dir = getattr(self, '_vision_captures_dir', None)
        if captures_dir is None:
            return Response(
                503, 'Service Unavailable', Headers(),
                b'Vision captures directory not configured',
            )

        image_path = Path(captures_dir) / f'{object_id}.jpg'
        if not image_path.exists():
            return Response(404, 'Not Found', Headers(), b'Image not found')

        try:
            image_data = image_path.read_bytes()
            return Response(
                200,
                'OK',
                Headers({
                    'Content-Type': 'image/jpeg',
                    'Content-Length': str(len(image_data)),
                    'Cache-Control': 'no-cache',
                }),
                image_data,
            )
        except Exception:
            logger.exception('Failed to read vision image %s', image_path)
            return Response(500, 'Internal Server Error', Headers(), b'Read error')

    # ------------------------------------------------------------------
    # Broadcasting state
    # ------------------------------------------------------------------
    def broadcast_status(self, status: WorkflowStatus, extra_details: Dict[str, Any] | None = None) -> None:
        """Push current workflow status to all connected clients.

        Includes subsystem configuration so the frontend can build its
        subsystem cards dynamically.
        """
        status_dict = status.to_dict()
        # Include subsystem config if available
        if self._subsystem_config is not None:
            status_dict["subsystems_config"] = self._subsystem_config
            logger.debug("Including subsystem_config in broadcast (%d subsystems)", len(self._subsystem_config))
        else:
            logger.debug("subsystem_config is None, not including in broadcast")
        # Include state machine graph definitions (subsystem + object SMs)
        if self._state_machine_defs is not None:
            status_dict.update(self._state_machine_defs)
        # Include debug topic descriptors (only when launched with --debug)
        if self._debug_topics is not None:
            status_dict["debug"] = {
                "enabled": True,
                "topics": self._debug_topics,
            }
        # Include simulation info (only when launched with --simulation)
        if self._simulation_info is not None:
            status_dict["simulation"] = self._simulation_info
        # Include any extra details (e.g. object workflow state order/colors)
        if extra_details:
            status_dict.update(extra_details)

        payload = EventPayload(
            event_type=BackendEvent.WORKFLOW_STATE_CHANGED.value,
            details=status_dict,
        ).to_dict()
        self._last_status_payload = payload
        # Capture clients list while holding thread-safe lock
        with self._broadcast_lock:
            clients = list(self._connected_clients)
        if self._event_loop is not None and self._event_loop.is_running():
            asyncio.run_coroutine_threadsafe(self._broadcast(payload, clients), self._event_loop)

    def broadcast(self, payload: Dict[str, Any]) -> None:
        """Broadcast an arbitrary payload to all connected clients.

        This is used for events that are not workflow state changes,
        such as subsystem state changes or progress updates.
        """
        # Capture clients list while holding thread-safe lock
        with self._broadcast_lock:
            clients = list(self._connected_clients)
        if self._event_loop is not None and self._event_loop.is_running():
            asyncio.run_coroutine_threadsafe(self._broadcast(payload, clients), self._event_loop)

    def set_subsystem_config(self, config_list: List[Dict[str, Any]]) -> None:
        """Set the subsystem configuration to broadcast with status updates."""
        self._subsystem_config = config_list
        logger.info("Subsystem config set: %d subsystems", len(config_list))

    def set_simulation_info(self, info: Optional[Dict[str, Any]]) -> None:
        """Set the simulation info broadcast with every status update.

        Only called when the orchestrator runs with --simulation: it tells
        the frontend that per-subsystem simulation toggles are available
        and which subsystems are currently simulated, so it can render the
        SIM/REAL toggle on each subsystem card. Updated whenever the
        operator toggles a subsystem.
        """
        self._simulation_info = info
        if info is not None:
            logger.info(
                "Simulation info set: %d/%d subsystems simulated",
                len(info.get("simulated", [])), len(info.get("available", [])),
            )

    def set_debug_topics(self, topics: Dict[str, List[Dict[str, Any]]]) -> None:
        """Set the debug topic descriptors (subsystem -> topics the real
        subsystem is expected to publish, with default payloads).

        Only called when the orchestrator runs with --debug; the descriptor
        travels with every status broadcast so the frontend's subsystem
        inspector can render the user-driven MQTT injection selector.
        """
        self._debug_topics = topics
        logger.info("Debug topics set: %d subsystems", len(topics))

    def set_vision_captures_dir(self, captures_dir: str) -> None:
        """Set the vision system captures directory for serving images.

        Called by the orchestrator when the vision subsystem is real.
        The directory should contain {object_id}.jpg files."""
        self._vision_captures_dir = captures_dir
        logger.info("Vision captures directory set: %s", captures_dir)

    def set_state_machine_definitions(
        self,
        subsystem_defs: Dict[str, Dict[str, Any]],
        object_def: Optional[Dict[str, Any]] = None,
        workflow_def: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Set state machine graph definitions to broadcast with status.

        The definitions come from the same YAML files that drive the
        engines (subsystem adapters + object blueprint + workflow), so the
        frontend always renders the actual machine, not a hardcoded copy.
        The workflow definition carries the operator-event metadata: the
        GUI derives its operator-button matrix from it (F1).
        """
        self._state_machine_defs = {
            "subsystem_state_machines": subsystem_defs,
            "object_state_machine": object_def,
            "workflow_state_machine": workflow_def,
        }
        logger.info(
            "State machine definitions set: %d subsystems, object=%s, workflow=%s",
            len(subsystem_defs),
            "yes" if object_def else "no",
            "yes" if workflow_def else "no",
        )

    def set_workflow_display_config(
        self,
        state_order: List[str],
        state_colors: Dict[str, str],
        state_messages: Optional[Dict[str, str]] = None,
        final_states: Optional[List[str]] = None,
        ready_state: str = "ready",
        alias_pattern: str = r"^[A-Za-z0-9_\-\. ]{1,64}$",
    ) -> None:
        """Set object workflow display config to broadcast with status
        updates: state order, colors, per-workflow-state display messages
        (global.yaml `workflow_states`), the object journey's final states
        (object.yaml — the GUI's "done" styling, F4), and the shared
        vocabulary the UI must not re-hardcode (ready state for status
        payloads, alias pattern for the input constraint — F5/F7).
        """
        self._workflow_display_config = {
            "state_order": state_order,
            "state_colors": state_colors,
            "state_messages": state_messages or {},
            "final_states": final_states or [],
            "ready_state": ready_state,
            "alias_pattern": alias_pattern,
        }
        logger.info(
            "Workflow display config set: %d states, %d messages",
            len(state_order),
            len(state_messages or {}),
        )



    async def _broadcast(self, payload: Dict[str, Any], clients: list) -> None:
        for ws in clients:
            try:
                await ws.send(json.dumps(payload))
            except Exception:
                pass

    def broadcast_with_display_config(self, status: WorkflowStatus) -> None:
        """Broadcast status including workflow display config (state order/colors)."""
        extra = None
        if self._workflow_display_config is not None:
            extra = self._workflow_display_config
        self.broadcast_status(status, extra_details=extra)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Start the WebSocket server in a background thread.

        Raises RuntimeError if the server cannot bind (e.g. the port is
        already in use). Deliberately NO reuse_port: a second listener on
        the same port would make the kernel load-balance operator
        connections across two orchestrator instances with divergent
        state (a silent "process swamp").
        """
        self._shutdown_event.clear()
        self._start_error = None
        self._startup_done = threading.Event()
        loop = asyncio.new_event_loop()
        self._event_loop = loop

        async def _run() -> None:
            # websockets 14.x API:
            # websockets.serve() returns a 'serve' object that needs to be awaited
            # to get the actual Server instance. The bind happens here.
            # process_request handles HTTP requests (e.g., vision images)
            async def _process_request(connection, request):
                if request.path.startswith('/api/vision-image/'):
                    return await self._handle_vision_image_request(request)
                return None  # Let websockets handle WebSocket upgrade

            try:
                serve_obj = websockets.serve(
                    self._ws_handler,
                    self.host,
                    self.port,
                    process_request=_process_request,
                )
                self._server = await serve_obj
            except Exception as exc:
                self._start_error = exc
                self._startup_done.set()
                logger.error(
                    "Frontend server failed to bind ws://%s:%d: %s",
                    self.host, self.port, exc,
                )
                return
            logger.info("Frontend server listening on ws://%s:%d", self.host, self.port)
            self._startup_done.set()
            # Wait until the server is closed (by stop())
            await self._server.wait_closed()

        self._thread = threading.Thread(
            target=lambda: loop.run_until_complete(_run()),
            daemon=False,
        )
        self._thread.start()

        # Wait for the bind attempt to finish and fail loudly on error.
        if not self._startup_done.wait(timeout=10):
            raise RuntimeError(
                f"Frontend server did not start within 10s on "
                f"{self.host}:{self.port}"
            )
        if self._start_error is not None:
            raise RuntimeError(
                f"Frontend server could not start on {self.host}:{self.port} "
                f"({self._start_error}). Is another orchestrator already "
                "running? Stop it first or use a different port."
            ) from self._start_error

    async def _shutdown_server(self) -> None:
        """Close the server and wait for all connections to drain.

        Must run on the server's own event loop: websockets 14's
        ``Server.close()`` schedules its work with ``loop.create_task()``,
        which is NOT thread-safe when called from another thread (the loop
        is never woken and ``wait_closed()`` hangs forever).

        Live client connections are closed explicitly: ``wait_closed()``
        only completes once every handler has finished, and a client that
        stays connected keeps the (stopped) server bound to its port — a
        restart on the same port would then leave a zombie server serving
        commands to a dead orchestrator.
        """
        if self._server is not None:
            self._server.close()
            async with self._lock:
                clients = list(self._connected_clients)
            for websocket in clients:
                try:
                    await websocket.close()
                except Exception:  # noqa: BLE001 - already-closed clients
                    pass
            await self._server.wait_closed()

    def stop(self) -> None:
        """Stop the WebSocket server and wait for it to fully shut down."""
        # Signal shutdown on the server's event loop, from this thread, in a
        # thread-safe way. The server thread exits on its own once the close
        # completes (its run_until_complete(_run()) returns).
        if (
            self._server is not None
            and self._event_loop is not None
            and self._event_loop.is_running()
        ):
            future = asyncio.run_coroutine_threadsafe(
                self._shutdown_server(), self._event_loop
            )
            try:
                future.result(timeout=2.0)
            except Exception:
                logger.exception("Timed out waiting for server shutdown")

        # Wait for the server thread to exit (should be immediate now).
        # We must NOT try to close the event loop from another thread.
        # The event loop will be garbage-collected when the thread exits
        # and all references are dropped.
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)

        # Clear references so the event loop and server can be GC'd
        self._event_loop = None
        self._server = None
        self._shutdown_event.set()
