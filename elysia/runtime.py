"""Unified runtime orchestrator."""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional

from .api.server import RuntimeAPIServer
from .config import RuntimeConfig
from .events import EventBus
from .logging_config import setup_logging

if TYPE_CHECKING:
    from .core.proposal_system import ProposalSystem
    from .agents.webscout import WebScoutAgent

logger = logging.getLogger(__name__)


class ElysiaRuntime:
    """High-level orchestration layer for Architect-Core + agents + API."""

    def __init__(self, config: RuntimeConfig):
        self.config = config
        self.event_bus = EventBus()
        self._initialized = False
        self._running = False
        self._start_time: Optional[datetime] = None
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._heartbeat_stop = threading.Event()
        self._heartbeat_ready = threading.Event()
        self._lifecycle_lock = threading.RLock()
        # Status readers must never acquire the lifecycle lock: shutdown can
        # be joining a worker that is itself reading status.
        self._status_lock = threading.Lock()
        self._transitioning = False
        self._cleanup_required = False
        self._pending_stops = []
        self._proposal_needs_restart = False

        self.architect = None
        self.proposal_system: Optional[ProposalSystem] = None
        self.webscout: Optional[WebScoutAgent] = None
        self.api_server: Optional[RuntimeAPIServer] = None
        # Subscribe once, independently of the number of init attempts.
        self._wire_event_logging()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def init(self) -> None:
        with self._lifecycle_lock:
            if self._transitioning:
                raise RuntimeError("Runtime lifecycle transition in progress")
            if self._cleanup_required:
                raise RuntimeError("Runtime cleanup incomplete; retry stop() before initializing")
            if self._running:
                return
            self._transitioning = True
            try:
                self._initialize_owned()
            except BaseException:
                self._set_started_at(None)
                self._cleanup_started_components()
                raise
            finally:
                self._transitioning = False

    def _own_proposal_system(self) -> None:
        if self.proposal_system is None:
            return
        watcher = getattr(self.proposal_system, "watcher", None)
        entry = ("proposal system", self.proposal_system.shutdown, watcher, "_thread")
        if entry not in self._pending_stops:
            self._pending_stops.append(entry)

    def _initialize_owned(self) -> None:
        """Called only during an init/start transition, with shared rollback."""
        if self._initialized:
            self._own_proposal_system()
            watcher = getattr(self.proposal_system, "watcher", None)
            if self._proposal_needs_restart and watcher is not None:
                watcher.start()
                self._proposal_needs_restart = False
            return

        # A failed initialization is retried only after cleanup established
        # that its prior generation is retired.
        self._proposal_needs_restart = False
        setup_logging(level=self.config.log_level)
        self._load_api_keys()
        self._init_architect()
        self._init_proposal_system()
        self._own_proposal_system()

        if self.config.enable_webscout:
            self._init_webscout()

        if self.config.enable_api:
            self._init_api_server()

        self.event_bus.emit(
            "runtime", "initialized", {"mode": self.config.mode, "env": self.config.env}
        )
        self._initialized = True

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._transitioning:
                raise RuntimeError("Runtime lifecycle transition in progress")
            if self._running:
                logger.warning("Runtime already running")
                return
            if self._cleanup_required:
                raise RuntimeError("Runtime cleanup incomplete; retry stop() before starting")

            self._transitioning = True
            try:
                try:
                    self._initialize_owned()
                    self._heartbeat_stop.clear()
                    self._heartbeat_ready.clear()

                    # Start the worker before optionals, but do not let it
                    # publish until all synchronous startup calls succeeded.
                    self._start_heartbeat()
                    if self.api_server:
                        self._pending_stops.append((
                            "API server", self.api_server.stop, self.api_server, "_thread",
                        ))
                        self.api_server.start()

                    if self.webscout:
                        self._pending_stops.append((
                            "WebScout", self.webscout.stop, self.webscout, "_background_thread",
                        ))
                        self.webscout.start_background_loop()

                    self._set_started_at(datetime.now(timezone.utc))
                    logger.info("ElysiaRuntime started (mode=%s)", self.config.mode)
                    self.event_bus.emit("runtime", "started", {"mode": self.config.mode})
                    self._heartbeat_ready.set()
                except BaseException:
                    # Roll back even a component that started and then raised.
                    # Keep the original startup exception, not a cleanup error.
                    self._set_started_at(None)
                    self._cleanup_started_components()
                    raise
            finally:
                self._transitioning = False

    def _cleanup_started_components(self) -> None:
        """Retire only attempted components; unresolved cleanup fences retry."""
        self._heartbeat_stop.set()
        self._heartbeat_ready.set()  # wake a gated, unsuccessful start
        failed = False
        thread = self._heartbeat_thread
        try:
            if thread and thread.is_alive():
                thread.join(timeout=2)
                if thread.is_alive():
                    raise RuntimeError("Heartbeat worker did not stop")
        except BaseException:
            failed = True
            logger.exception("Failed to stop heartbeat during runtime cleanup")

        remaining = []
        for entry in reversed(self._pending_stops):
            name, stop, owner, thread_attr = entry
            try:
                if name == "proposal system" and owner is not None:
                    # Preserve the watcher's existing restart intent even if
                    # shutdown raises or leaves its worker alive.
                    self._proposal_needs_restart = (
                        self._proposal_needs_restart or getattr(owner, "_running", False)
                    )
                stop()
                worker = getattr(owner, thread_attr, None)
                # A real proposal watcher owns an independent retirement
                # witness. A failed/interrupted join can make is_alive lie;
                # never discard its ownership solely on that observation.
                retirement = (getattr(owner, "wait_until_retired", None)
                              if name == "proposal system" else None)
                if retirement is not None:
                    if not retirement(timeout=6):
                        raise RuntimeError(f"{name} did not retire")
                # Other existing optional loops (and synthetic legacy stubs)
                # may still be sleeping beyond their own short stop join.
                elif worker is not None and worker.is_alive():
                    if name == "proposal system" and not getattr(owner, "_running", False):
                        worker.join(timeout=6)
                    elif name == "WebScout" and not getattr(owner, "_running", False):
                        worker.join(timeout=31)
                if ((worker is not None and worker.is_alive())
                        or getattr(owner, "running", False)
                        or getattr(owner, "_running", False)):
                    raise RuntimeError(f"{name} did not stop")
            except BaseException:
                remaining.append(entry)
                failed = True
                logger.exception("Failed to stop %s during runtime cleanup", name)

        self._pending_stops = list(reversed(remaining))
        self._cleanup_required = failed

    def stop(self) -> None:
        with self._lifecycle_lock:
            if self._transitioning:
                raise RuntimeError("Runtime lifecycle transition in progress")
            if not self._running and not self._cleanup_required and not self._pending_stops:
                return

            self._transitioning = True
            try:
                logger.info("Stopping ElysiaRuntime...")
                self._set_started_at(None)
                self._cleanup_started_components()
                if self._cleanup_required:
                    raise RuntimeError("Runtime cleanup incomplete; retry stop() before starting")
                self.event_bus.emit("runtime", "stopped", {})
            finally:
                self._transitioning = False

    # ------------------------------------------------------------------
    # Component initialization helpers
    # ------------------------------------------------------------------
    def _wire_event_logging(self) -> None:
        log = logging.getLogger("elysia.events")

        def _log_event(event):
            log.info("[%s] %s %s", event.source, event.type, json.dumps(event.payload))

        self.event_bus.subscribe(_log_event)

    def _load_api_keys(self) -> None:
        try:
            from load_api_keys import load_api_keys

            loaded = load_api_keys()
            if loaded:
                logger.info("Loaded %s API keys", len(loaded))
        except Exception as exc:
            logger.warning("API key loader unavailable: %s", exc)

    def _init_architect(self) -> None:
        try:
            from architect_core import ArchitectCore

            self.architect = ArchitectCore()
            self.event_bus.emit("architect", "initialized", {"status": "ok"})
        except Exception as exc:
            logger.warning("Architect-Core unavailable: %s", exc)
            self.architect = None

    def _init_proposal_system(self) -> None:
        try:
            from .core.proposal_system import ProposalSystem

            self.proposal_system = ProposalSystem(
                proposals_root=Path(self.config.proposals_root),
                event_bus=self.event_bus,
                enable_watcher=True,
                defer_activation=True,
            )
            self._own_proposal_system()
            self.proposal_system.activate()
        except Exception as exc:
            logger.error("Failed to initialize proposal system: %s", exc)
            raise

    def _init_webscout(self) -> None:
        if not self.proposal_system:
            logger.warning("Proposal system not available, cannot initialize WebScout")
            self.webscout = None
            return

        try:
            from .agents.webscout import WebScoutAgent

            self.webscout = WebScoutAgent(
                proposals_root=Path(self.config.proposals_root),
                proposal_system=self.proposal_system,
                event_bus=self.event_bus,
                require_api_keys=self.config.require_api_keys,
            )
        except Exception as exc:
            logger.warning("WebScout unavailable: %s", exc)
            self.webscout = None

    def _init_api_server(self) -> None:
        self.api_server = RuntimeAPIServer(
            status_provider=self.get_status,
            event_bus=self.event_bus,
            host=self.config.api_host,
            port=self.config.api_port,
            proposal_system=self.proposal_system,
            webscout=self.webscout,
            architect=self.architect,
        )

    def _start_heartbeat(self) -> None:
        def _loop():
            self._heartbeat_ready.wait()
            while not self._heartbeat_stop.is_set():
                running, uptime = self._status_snapshot()
                if not running or self._heartbeat_stop.is_set():
                    break
                payload = {
                    "running": running,
                    "uptime": uptime,
                    "proposals": len(
                        self.proposal_system.list_proposals()
                    )
                    if self.proposal_system
                    else 0,
                }
                if self._heartbeat_stop.is_set():
                    break
                self.event_bus.emit("runtime", "heartbeat", payload)
                self._heartbeat_stop.wait(timeout=60)

        self._heartbeat_thread = threading.Thread(target=_loop, daemon=True)
        self._heartbeat_thread.start()

    # ------------------------------------------------------------------
    # Status helpers
    # ------------------------------------------------------------------
    def _set_started_at(self, started_at: Optional[datetime]) -> None:
        with self._status_lock:
            self._start_time = started_at
            self._running = started_at is not None

    def _status_snapshot(self) -> tuple[bool, float]:
        # Do not hold either lock across the clock read. If shutdown or a
        # restart overlaps that read, sample the current generation afterward.
        with self._status_lock:
            if not self._running:
                return False, 0.0
        now = datetime.now(timezone.utc)
        with self._status_lock:
            started_at = self._start_time
            running = self._running
        if not running or started_at is None:
            return False, 0.0
        # A concurrent restart may have committed after our clock sample.
        return True, max(0.0, (now - started_at).total_seconds())

    def get_uptime_seconds(self) -> float:
        return self._status_snapshot()[1]

    def get_status(self) -> Dict[str, Any]:
        """Get runtime status - optimized for fast response (no proposal loading)."""
        # Fast path: just count proposal directories, don't load metadata
        proposal_count = 0
        if self.proposal_system:
            try:
                proposals_root = self.proposal_system.proposals_root
                if proposals_root.exists():
                    # Ultra-fast: just count directories with metadata.json
                    proposal_count = sum(
                        1 for p in proposals_root.iterdir()
                        if p.is_dir() and (p / "metadata.json").exists()
                    )
            except Exception as e:
                logger.debug(f"Error counting proposals: {e}")
        
        running, uptime = self._status_snapshot()
        return {
            "mode": self.config.mode,
            "env": self.config.env,
            "running": running,
            "uptime_seconds": uptime,
            "components": {
                "architect": bool(self.architect),
                "proposal_system": bool(self.proposal_system),
                "webscout": bool(self.webscout),
                "api_server": self.api_server.running if self.api_server else False,
            },
            "proposal_count": proposal_count,
            # Don't load proposals here - UI should call /api/proposals separately
        }

