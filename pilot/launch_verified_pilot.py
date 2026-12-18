#!/usr/bin/env python3
"""
Launch Elysia Verified Pilot (contained runtime + dedicated persistent store).

- Loopback UI only
- Contained disables enforced (autonomy/providers/learning workers off)
- Never attaches to an unidentified listener
- Never terminates unrelated processes when the preferred port is busy
- Reports application base SHA separately from delivery commit; dirty trees are not
  labeled as an exact verified delivery SHA
"""
from __future__ import annotations

import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_PILOT_DIR = Path(__file__).resolve().parent
if str(_PILOT_DIR) not in sys.path:
    sys.path.insert(0, str(_PILOT_DIR))

from pilot_identity import (
    expected_entry_path,
    format_identity_report,
    load_runtime_record,
    query_process_snapshot,
    read_delivery_identity,
    verify_live_ownership,
    write_runtime_record,
)
from pilot_paths import (
    APPLICATION_BASE_SHA,
    INBOX_DIR,
    LAUNCH_LOG,
    PID_FILE,
    PILOT_DATA_ROOT,
    PILOT_MARKER,
    PILOT_PYTHON,
    PILOT_SOURCE_ROOT,
    PORT_SCAN_END,
    PREFERRED_UI_HOST,
    PREFERRED_UI_PORT,
    RUNTIME_DIR,
    RUNTIME_JSON,
)


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) == 0


def _choose_port(host: str) -> int:
    """Prefer PREFERRED_UI_PORT; if busy, scan upward. Never kill holders."""
    if not _port_in_use(host, PREFERRED_UI_PORT):
        return PREFERRED_UI_PORT
    print(
        f"Port {PREFERRED_UI_PORT} on {host} is already in use. "
        f"Scanning {PREFERRED_UI_PORT + 1}-{PORT_SCAN_END} for a free loopback port "
        "(will not stop unidentified listeners).",
        flush=True,
    )
    for port in range(PREFERRED_UI_PORT + 1, PORT_SCAN_END + 1):
        if not _port_in_use(host, port):
            print(f"Using free port {port}.", flush=True)
            return port
    raise SystemExit(
        f"ERROR: no free loopback port in {PREFERRED_UI_PORT}-{PORT_SCAN_END}. "
        "Free a port manually, then relaunch. Refusing to attach to or kill unknown listeners."
    )


def _owned_process(pid: int, runtime: dict) -> bool:
    """Revalidate the bound process, closing temporary handles on every path."""
    verdict = verify_live_ownership(pid, runtime)
    bound = verdict.bound
    try:
        return bool(verdict.owned and bound is not None and bound.is_still_running()
                    and bound.refresh_times_match(str(runtime.get("process_create_filetime") or "")))
    finally:
        if bound is not None:
            bound.close()


def _already_running() -> bool:
    """True only for a live owned process, not a ready dashboard."""
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        runtime = json.loads(RUNTIME_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(runtime, dict) and _owned_process(pid, runtime)


def _dashboard_attempt(host: str, port: int) -> str | None:
    """Direct local HTTP proof from the existing dashboard readiness route."""
    if host != PREFERRED_UI_HOST or type(port) is not int or not 1 <= port <= 65535:
        return None
    connection = http.client.HTTPConnection(host, port, timeout=0.4)
    try:
        connection.request("GET", "/api/ping", headers={
            "X-Elysia-Readiness-Probe": "1", "Connection": "close",
        })
        response = connection.getresponse()
        marker = response.getheader("X-Elysia-Dashboard-Attempt")
        if (response.status == 200 and isinstance(marker, str) and len(marker) == 32
                and all(c in "0123456789abcdef" for c in marker)):
            return marker
        return None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        connection.close()


def _matching_dashboard_ready(runtime: dict) -> bool:
    """Require matching HTTP attempt, OS listener owner and live process identity."""
    from pilot_exclusion import find_conflicting_listener

    host, port, pid = runtime.get("ui_host"), runtime.get("ui_port"), runtime.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    first = _dashboard_attempt(host, port)
    if first is None:
        return False
    owner = find_conflicting_listener(
        entry=expected_entry_path(), data_root=PILOT_DATA_ROOT, host=host, target_port=port,
    )
    if not owner or owner.get("uncertain") or owner.get("pid") != pid or owner.get("port") != port:
        return False
    # Re-probe the same dashboard attempt across the OS ownership observation.
    return _dashboard_attempt(host, port) == first and _owned_process(pid, runtime)


def _write_runtime(runtime: dict) -> None:
    write_runtime_record(RUNTIME_JSON, runtime)


def _set_launch_status(runtime: dict, status: str, *, ready: bool = False) -> None:
    runtime.update(ok=ready, dashboard_ready=ready, launch_status=status,
                   readiness_checked_utc=datetime.now(timezone.utc).isoformat())
    _write_runtime(runtime)


def _optional_startup_sync_check() -> None:
    """Fetch/status only. Never blocks launch permanently; never mutates git history."""
    flag = (os.environ.get("ELYSIA_SYNC_ON_LAUNCH") or "1").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return
    sync_script = PILOT_SOURCE_ROOT / "tools" / "windows_sync" / "sync_check.py"
    if not sync_script.is_file():
        return
    try:
        proc = subprocess.run(
            [str(PILOT_PYTHON), str(sync_script)],
            cwd=str(PILOT_SOURCE_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"NOTE: startup sync check skipped ({exc})", flush=True)
        return
    out = (proc.stdout or "").strip()
    if out:
        print("--- GitHub sync check ---", flush=True)
        print(out, flush=True)
        print("-------------------------", flush=True)
    if proc.returncode not in (0, 2):
        print(f"NOTE: sync check exit={proc.returncode}", flush=True)


def main() -> int:
    if not PILOT_PYTHON.is_file():
        print(f"ERROR: interpreter missing: {PILOT_PYTHON}", file=sys.stderr)
        return 2
    if not PILOT_SOURCE_ROOT.is_dir():
        print(f"ERROR: pilot source missing: {PILOT_SOURCE_ROOT}", file=sys.stderr)
        return 2

    _optional_startup_sync_check()

    delivery = read_delivery_identity()
    print(format_identity_report(delivery), flush=True)
    if not delivery.get("exact_verified_delivery"):
        print(
            "NOTE: checkout is not an exact clean delivery SHA "
            f"(status={delivery.get('delivery_status')}). "
            "Do not treat this run as the frozen verified candidate.",
            flush=True,
        )

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    (PILOT_DATA_ROOT / "logs").mkdir(parents=True, exist_ok=True)
    (PILOT_DATA_ROOT / "temp").mkdir(parents=True, exist_ok=True)
    (PILOT_DATA_ROOT / "memory").mkdir(parents=True, exist_ok=True)
    INBOX_DIR.mkdir(parents=True, exist_ok=True)

    entry = expected_entry_path()
    if not entry.is_file():
        print(f"ERROR: contained entry missing: {entry}", file=sys.stderr)
        return 2

    from pilot_exclusion import try_acquire_launch_claim

    # Serialize both existing-instance revalidation and new spawn against STOP.
    # Do not clear a live child's marker until a new spawn is authorized.
    claim, claim_reason = try_acquire_launch_claim(
        data_root=PILOT_DATA_ROOT, blocking=False, clear_lifetime_ready=False,
    )
    if claim is None:
        print(f"REFUSING launch: cannot acquire lifecycle claim ({claim_reason}).",
              file=sys.stderr)
        return 3
    try:
        if _already_running():
            try:
                runtime = json.loads(RUNTIME_JSON.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return 1
            if not isinstance(runtime, dict):
                return 1
            if runtime.get("launch_status") == "stopping":
                print("Pilot shutdown status is unresolved. Retry STOP before launch.",
                      file=sys.stderr)
                return 1
            ready = _matching_dashboard_ready(runtime)
            runtime["process_started"] = True
            _set_launch_status(runtime, "ready" if ready else "owned_process_not_ready", ready=ready)
            if not ready:
                print("Pilot process exists, but matching dashboard readiness is not verified. "
                      "Use STOP script before retrying.", file=sys.stderr, flush=True)
                return 1
            print(f"Pilot already running with verified matching dashboard at {runtime.get('url')}.",
                  flush=True)
            return 0
        return _launch_under_claim(entry, delivery, claim)
    finally:
        claim.release()


def _launch_under_claim(entry: Path, delivery: dict, claim) -> int:
    from pilot_exclusion import lifetime_ready_path, wait_for_lifetime_ready, writer_exclusion_status

    # Own claim must be passed through: launch_claim_is_held cannot see self-held locks.
    # Pass this module's PID/runtime paths so disposable/configured roots are not
    # confused with the default installation pilot_paths constants.
    excl = writer_exclusion_status(
        entry=entry,
        data_root=PILOT_DATA_ROOT,
        own_launch_claim=claim,
        pid_file=PID_FILE,
        runtime_json=RUNTIME_JSON,
    )
    launch_hold = excl.get("hold")
    if not excl.get("safe_to_write"):
        print(
            f"REFUSING launch: cannot establish exclusive writer ownership "
            f"({excl.get('reason')}).",
            file=sys.stderr,
        )
        return 3

    try:
        # Startup inbox scan only after exclusion — still before UI spawn.
        try:
            from inbox_import import scan_inbox_to_memory

            inbox_report = scan_inbox_to_memory(
                apply=True,
                allow_while_pilot_running=False,
                exclusion_hold=launch_hold,
            )
            print(
                f"Inbox scan: scanned={inbox_report['scanned']} "
                f"imported={inbox_report['imported']} "
                f"duplicates={inbox_report['duplicates']} "
                f"rejected={inbox_report['rejected']} "
                f"path={inbox_report['inbox_dir']}",
                flush=True,
            )
            for err in inbox_report.get("errors") or []:
                print(f"Inbox reject: {err}", flush=True)
            if not inbox_report.get("ok", True) and any(
                str(e).startswith("REFUSING") for e in (inbox_report.get("errors") or [])
            ):
                return 3
        except Exception as exc:
            print(f"WARNING: inbox scan skipped ({exc})", flush=True)

        # Exclusive writer ownership is established. Invalidate the previous
        # readiness record before removing its PID recovery evidence. Keep a
        # matching prior identity in the intermediate record so STOP can still
        # reconcile if PID unlink fails or the launcher is interrupted.
        pending = {"process_started": False, "marker": PILOT_MARKER}
        if PID_FILE.exists():
            stale_pid = int(PID_FILE.read_text(encoding="utf-8").strip())
            prior, _ = load_runtime_record(RUNTIME_JSON)
            same_pid = prior is not None and type(prior.get("pid")) is int and prior["pid"] == stale_pid
            invalidated = dict(prior) if same_pid else {}
            invalidated.pop("stopped_utc", None)
            invalidated.update(pid=stale_pid, process_started=False, stop_ok=False, marker=PILOT_MARKER)
            _set_launch_status(invalidated, "previous_process_invalidated")
            print("Stale PID/runtime record invalidated; clearing PID before new launch.", flush=True)
            PID_FILE.unlink(missing_ok=True)

        # Only the exclusive new launch may clear the previous lifetime marker.
        lifetime_ready_path(PILOT_DATA_ROOT).unlink(missing_ok=True)
        host = PREFERRED_UI_HOST
        _set_launch_status(pending, "launching")
        port = _choose_port(host)

        shutdown_token = secrets.token_hex(16)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["ELYSIA_DISPOSABLE_ROOT"] = str(PILOT_DATA_ROOT)
        env["TEMP"] = str(PILOT_DATA_ROOT / "temp")
        env["TMP"] = str(PILOT_DATA_ROOT / "temp")
        env["ELYSIA_PILOT_MARKER"] = PILOT_MARKER
        env["ELYSIA_PILOT_SHUTDOWN_TOKEN"] = shutdown_token
        # Local intelligence: explicit installed Ollama model only (no download / no cloud).
        # Operator may override ELYSIA_LOCAL_MODEL before launch; unset disables Ask local model.
        env.setdefault("ELYSIA_LOCAL_MODEL", "llama3.2:3b")

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

        cmd = [
            str(PILOT_PYTHON),
            str(entry),
            "--disposable-root",
            str(PILOT_DATA_ROOT),
            "--enable-ui",
            "--auto-start-ui",
            "--ui-host",
            host,
            "--ui-port",
            str(port),
            "--keep-alive",
        ]

        log_f = LAUNCH_LOG.open("a", encoding="utf-8")
        log_f.write(
            f"\n--- launch {datetime.now(timezone.utc).isoformat()} "
            f"base={APPLICATION_BASE_SHA} delivery={delivery.get('delivery_commit')} "
            f"status={delivery.get('delivery_status')} port={port} ---\n"
        )
        log_f.flush()

        # Keep mutex held through Popen so an interloper at the spawn boundary cannot
        # acquire the instance mutex. Release immediately after spawn returns so the
        # child can take the lifetime hold; launch claim remains until final status.
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(PILOT_SOURCE_ROOT),
                env=env,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
        except Exception:
            _set_launch_status(pending, "spawn_failed")
            raise
        finally:
            log_f.close()

    finally:
        if launch_hold is not None:
            launch_hold.release()

    pending.update(process_started=True, pid=proc.pid)
    _set_launch_status(pending, "waiting_for_lifetime")
    if not wait_for_lifetime_ready(data_root=PILOT_DATA_ROOT, timeout_sec=90.0):
        _set_launch_status(pending, "lifetime_unverified")
        print(
            "ERROR: child did not publish lifetime.ready under launch claim. "
            "Refusing to treat this as a successful exclusive launch.",
            file=sys.stderr,
        )
        try:
            proc.terminate()
        except OSError:
            pass
        return 1

    # Keep the launch claim through the final readiness status: a second
    # launcher cannot publish a new attempt while this one still finalizes.
    # Capture live identity via OS handle (creation time + image path), then cmdline
    from pilot_winprocess import BoundProcess

    bound = None
    snap = None
    for _ in range(30):
        if proc.poll() is not None:
            break
        bound, berr = BoundProcess.open(proc.pid)
        if bound is not None:
            snap = query_process_snapshot(proc.pid)
            if snap is not None:
                break
            bound.close()
            bound = None
        time.sleep(0.1)
    if bound is None or snap is None or proc.poll() is not None:
        if bound is not None:
            bound.close()
        _set_launch_status(pending, "process_exited" if proc.poll() is not None else "identity_unverified")
        print(
            f"ERROR: spawned pid {proc.pid} but could not bind process identity. Aborting.",
            file=sys.stderr,
        )
        try:
            proc.terminate()
        except OSError:
            pass
        return 1

    create_ft = bound.create_filetime
    image = bound.image_path
    bound.close()

    PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    runtime = {
        "ok": False,
        "dashboard_ready": False,
        "process_started": True,
        "marker": PILOT_MARKER,
        "application_base_sha": APPLICATION_BASE_SHA,
        "delivery_commit": delivery.get("delivery_commit"),
        "delivery_status": delivery.get("delivery_status"),
        "exact_verified_delivery": bool(delivery.get("exact_verified_delivery")),
        "tracked_modifications": delivery.get("tracked_modifications") or [],
        "untracked_product_paths": delivery.get("untracked_product_paths") or [],
        # Deprecated single field — kept for older readers; equals application base only
        "source_sha": APPLICATION_BASE_SHA,
        "source_root": str(PILOT_SOURCE_ROOT),
        "data_root": str(PILOT_DATA_ROOT),
        "python": str(PILOT_PYTHON),
        "entry_point": str(entry),
        "pid": proc.pid,
        "process_create_filetime": create_ft,
        "process_executable": image,
        "command_line": snap.command_line,
        "shutdown_token": shutdown_token,
        "ui_host": host,
        "ui_port": port,
        "url": f"http://{host}:{port}/",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "security_note": (
            "Loopback contained pilot. Privileged routes gated; "
            "legacy dashboard is not claimed fully secure."
        ),
    }
    _set_launch_status(runtime, "waiting_for_dashboard")
    if not _owned_process(proc.pid, runtime):
        _set_launch_status(runtime, "identity_unverified")
        print("ERROR: spawned process identity is not verified; refusing dashboard success.",
              file=sys.stderr)
        # Popen owns the handle to this specific spawned process, never a PID retarget.
        try:
            proc.terminate()
        except OSError:
            pass
        return 1

    listening = False
    deadline = time.monotonic() + 30.0
    for _ in range(60):
        if proc.poll() is not None:
            _set_launch_status(runtime, "process_exited")
            print(
                f"ERROR: pilot process exited early (code {proc.returncode}). See {LAUNCH_LOG}",
                file=sys.stderr,
            )
            return 1
        if _matching_dashboard_ready(runtime):
            if proc.poll() is not None:
                _set_launch_status(runtime, "process_exited")
                return 1
            listening = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)

    if not listening:
        _set_launch_status(runtime, "process_exited" if proc.poll() is not None else "readiness_timeout")
        print(
            f"ERROR: timed out waiting for {host}:{port}. "
            f"Process still running (pid {proc.pid}); use STOP script. Log: {LAUNCH_LOG}",
            file=sys.stderr,
        )
        return 1

    _set_launch_status(runtime, "ready", ready=True)
    # The shutdown token remains in the local runtime record for the stop path,
    # not in console output.
    print(json.dumps({key: value for key, value in runtime.items() if key != "shutdown_token"},
                     indent=2), flush=True)
    print(f"Pilot dashboard verified at http://{host}:{port}/", flush=True)
    print(
        "Stop with STOP_ELYSIA_VERIFIED_PILOT.bat "
        "(cooperative shutdown; hard-kill only after live identity re-check).",
        flush=True,
    )

    try:
        os.startfile(f"http://{host}:{port}/")  # type: ignore[attr-defined]
    except OSError:
        pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
