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
        self._lifecycle_lock = threading.Lock()
        self._start_generation = 0

        self.architect = None
        self.proposal_system: Optional[ProposalSystem] = None
        self.webscout: Optional[WebScoutAgent] = None
        self.api_server: Optional[RuntimeAPIServer] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def init(self) -> None:
        if self._initialized:
            return

        # Shared with start(): a leftover watcher from failed implicit init
        # still owns proposal_system. Refuse before constructing a replacement.
        leftover_watcher = self._leftover_watcher()
        if leftover_watcher:
            raise RuntimeError(
                "ProposalWatcher previous generation is still stopping"
            )

        setup_logging(level=self.config.log_level)
        self._wire_event_logging()
        self._load_api_keys()

        self._init_architect()
        self._init_proposal_system()

        if self.config.enable_webscout:
            self._init_webscout()

        if self.config.enable_api:
            self._init_api_server()

        self._initialized = True
        self.event_bus.emit(
            "runtime", "initialized", {"mode": self.config.mode, "env": self.config.env}
        )

    def start(self) -> None:
        # Watcher ownership: init() starts the proposal watcher before start()
        # tracks workers. A cold start that later fails must stop that watcher,
        # including when implicit init itself raises after launching it.
        # Claim ownership before init() so a raise cannot skip rollback.
        # An explicit init() before start() keeps the deliberately created one.
        initialized_here = False
        try:
            if not self._initialized:
                # A previous failed implicit init may still own a stopping
                # watcher. Refuse before init() can replace that ProposalSystem.
                leftover_watcher = self._leftover_watcher()
                if leftover_watcher:
                    raise RuntimeError(
                        "ProposalWatcher previous generation is still stopping"
                    )
                initialized_here = True
                self.init()
        except BaseException:
            self._rollback_partial_start(stop_watcher=initialized_here)
            raise

        if self._running:
            logger.warning("Runtime already running")
            return

        self._start_time = datetime.now(timezone.utc)

        leftover_heartbeat = bool(
            self._heartbeat_thread and self._heartbeat_thread.is_alive()
        )
        leftover_watcher = self._leftover_watcher()
        watcher = (
            getattr(self.proposal_system, "watcher", None)
            if self.proposal_system
            else None
        )

        # A timed join can return while a previous emit/scan is still in
        # progress. Keep that generation's stop event set and refuse a second
        # worker before starting any replacement thread.
        if leftover_heartbeat:
            self._heartbeat_stop.set()
            self._heartbeat_thread.join(timeout=2)
            if self._heartbeat_thread.is_alive():
                raise RuntimeError(
                    "Heartbeat previous generation is still stopping"
                )
        if leftover_watcher:
            raise RuntimeError(
                "ProposalWatcher previous generation is still stopping"
            )

        watcher_started_here = False
        with self._lifecycle_lock:
            generation = self._start_generation
        try:
            if watcher:
                already_running = bool(watcher._running)
                try:
                    watcher.start()
                finally:
                    watcher_started_here = bool(watcher._running) and not already_running

            if self.api_server:
                self.api_server.start()

            if self.webscout:
                self.webscout.start_background_loop()

            # Launch heartbeat while public status is still False, then commit
            # _running only after Thread.start returns. Setting the flag first
            # made GET /api/status report running=true during a launch that
            # then failed (Issue #254 Vega 2026-12-15). The heartbeat loop
            # waits for this commit so the first sample is still True.
            launched_heartbeat, launched_stop = self._start_heartbeat()
            # A concurrent stop() can join the just-launched emitter while
            # Thread.start is still returning (Issue #254 Vega 2026-12-16).
            # That stop bumps the generation so this attempt must not claim
            # running=true without an emitter.
            with self._lifecycle_lock:
                if generation != self._start_generation:
                    superseded = True
                else:
                    self._running = True
                    superseded = False
            if superseded:
                # Do not call _rollback_partial_start: stop() already owns
                # shared workers, and a successor start may already have
                # committed (Issue #254 Vega 2026-12-17).
                self._abandon_superseded_start(launched_heartbeat, launched_stop)
                return
        except BaseException:
            # Embedding start() has no finally. Roll back workers this attempt
            # launched, including a watcher created by init() inside this start(),
            # and keep the original exception. _rollback_partial_start clears
            # _running so a failed heartbeat start does not block retry.
            self._rollback_partial_start(
                stop_watcher=watcher_started_here or initialized_here,
                generation=generation,
            )
            raise

        logger.info("ElysiaRuntime started (mode=%s)", self.config.mode)
        self.event_bus.emit("runtime", "started", {"mode": self.config.mode})

        # Keep the main thread alive when invoked via CLI.
        # Callers embedding the runtime can ignore this and manage their own loop.

    def _leftover_watcher(self) -> bool:
        """True when a prior watcher generation is still joining after stop."""
        watcher = (
            getattr(self.proposal_system, "watcher", None)
            if self.proposal_system
            else None
        )
        return bool(
            watcher
            and not watcher._running
            and watcher._thread
            and watcher._thread.is_alive()
        )

    def _abandon_superseded_start(
        self,
        heartbeat_thread: Optional[threading.Thread],
        stop_event: threading.Event,
    ) -> None:
        """Drop a cancelled start without tearing down a newer generation.

        stop() already bumped _start_generation and is responsible for shared
        workers. If a successor replaced the emitter, only the orphaned thread
        from this attempt is joined.
        """
        with self._lifecycle_lock:
            current = self._heartbeat_thread
        if heartbeat_thread is None or heartbeat_thread is current:
            return
        stop_event.set()
        if heartbeat_thread.is_alive():
            heartbeat_thread.join(timeout=2)

    def _rollback_partial_start(
        self,
        stop_watcher: bool = False,
        generation: Optional[int] = None,
    ) -> None:
        """Stop workers launched by a failed start() without claiming a stop event.

        stop_watcher covers a watcher this start() launched and a watcher that
        init() started because this start() invoked init() (cold start),
        including when that implicit init raises before _initialized is set.
        A concurrent stop()/successor start that advanced the generation owns
        the live workers; this rollback must not clear that generation.
        """
        with self._lifecycle_lock:
            if generation is not None and generation != self._start_generation:
                return
            self._running = False

        if self.webscout:
            try:
                self.webscout.stop()
            except Exception:
                logger.exception("Failed to stop WebScout during start rollback")

        if self.api_server:
            try:
                self.api_server.stop()
            except Exception:
                logger.exception("Failed to stop API server during start rollback")

        if stop_watcher and self.proposal_system:
            watcher = getattr(self.proposal_system, "watcher", None)
            if watcher and watcher._running:
                try:
                    watcher.stop()
                except Exception:
                    logger.exception(
                        "Failed to stop proposal watcher during start rollback"
                    )

        self._heartbeat_stop.set()
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            self._heartbeat_thread.join(timeout=2)

    def stop(self) -> None:
        # Watcher/API/heartbeat can exist before _initialized and _running are set
        # (init starts the watcher, then later sets the flags). Interrupt or stop()
        # during bring-up must still join that work. A pristine runtime is a no-op.
        if (
            not self._running
            and not self._initialized
            and self.proposal_system is None
            and self.api_server is None
            and self.webscout is None
            and not (self._heartbeat_thread and self._heartbeat_thread.is_alive())
        ):
            return

        logger.info("Stopping ElysiaRuntime...")
        with self._lifecycle_lock:
            self._start_generation += 1
            self._running = False

        if self.webscout:
            try:
                self.webscout.stop()
            except Exception:
                logger.exception("Failed to stop WebScout")

        if self.api_server:
            try:
                self.api_server.stop()
            except Exception:
                logger.exception("Failed to stop API server")

        if self.proposal_system:
            try:
                self.proposal_system.shutdown()
            except Exception:  # pragma: no cover
                logger.exception("Failed to shutdown proposal system")

        self._heartbeat_stop.set()
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            self._heartbeat_thread.join(timeout=2)

        self.event_bus.emit("runtime", "stopped", {})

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
            )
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

    def _start_heartbeat(self) -> tuple[threading.Thread, threading.Event]:
        if self._heartbeat_thread and self._heartbeat_thread.is_alive():
            raise RuntimeError(
                "Heartbeat previous generation is still stopping"
            )

        stop_event = threading.Event()
        self._heartbeat_stop = stop_event

        def _loop():
            # Do not emit until start() commits _running after this thread
            # actually launched. Emitting earlier sampled False (original
            # #254 first-heartbeat FAIL) or published running=true while
            # launch was still pending (Vega 2026-12-15 HTTP probe).
            while not self._running and not stop_event.is_set():
                if stop_event.wait(timeout=0.05):
                    return
            while not stop_event.is_set():
                payload = {
                    "running": self._running,
                    "uptime": self.get_uptime_seconds(),
                    "proposals": len(
                        self.proposal_system.list_proposals()
                    )
                    if self.proposal_system
                    else 0,
                }
                self.event_bus.emit("runtime", "heartbeat", payload)
                if stop_event.wait(timeout=60):
                    break

        thread = threading.Thread(target=_loop, daemon=True)
        self._heartbeat_thread = thread
        thread.start()
        return thread, stop_event

    # ------------------------------------------------------------------
    # Status helpers
    # ------------------------------------------------------------------
    def get_uptime_seconds(self) -> float:
        if not self._start_time:
            return 0.0
        return (datetime.now(timezone.utc) - self._start_time).total_seconds()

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
        
        return {
            "mode": self.config.mode,
            "env": self.config.env,
            "running": self._running,
            "uptime_seconds": self.get_uptime_seconds(),
            "components": {
                "architect": bool(self.architect),
                "proposal_system": bool(self.proposal_system),
                "webscout": bool(self.webscout),
                "api_server": self.api_server.running if self.api_server else False,
            },
            "proposal_count": proposal_count,
            # Don't load proposals here - UI should call /api/proposals separately
        }

