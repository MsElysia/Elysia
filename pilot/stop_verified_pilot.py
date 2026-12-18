#!/usr/bin/env python3
"""
Stop only a handle-verified Elysia Verified Pilot instance.

PID/runtime-marker match alone never authorizes termination.
Prefer cooperative shutdown.request (polled by owned runtime). Hard termination
uses the same OpenProcess handle that passed verification — never a fresh
numeric-PID taskkill after a reuse window. Uncertain absence/ownership fails closed.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

_PILOT_DIR = Path(__file__).resolve().parent
if str(_PILOT_DIR) not in sys.path:
    sys.path.insert(0, str(_PILOT_DIR))

from pilot_identity import (
    clear_shutdown_request,
    load_runtime_record,
    send_ctrl_c,
    verify_live_ownership,
    write_shutdown_request,
    write_runtime_record,
)
from pilot_paths import (
    PID_FILE,
    PILOT_DATA_ROOT,
    PREFERRED_UI_HOST,
    RUNTIME_JSON,
)
from pilot_winprocess import BoundProcess


def _port_in_use(host: str, port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) == 0


def _publish_status(runtime: dict, status: str, *, stop_ok: bool) -> bool:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    runtime.update(ok=False, dashboard_ready=False, stop_ok=stop_ok,
                   launch_status=status, readiness_checked_utc=stamp)
    if stop_ok:
        runtime["stopped_utc"] = stamp
    else:
        runtime.pop("stopped_utc", None)
    try:
        write_runtime_record(RUNTIME_JSON, runtime)
    except OSError:
        print("ERROR: could not persist pilot status; retaining PID for retry.",
              file=sys.stderr)
        return False
    return True


def _finish_stop(runtime: dict, *, status: str = "stopped", stop_ok: bool = True) -> int:
    # Publish the result BEFORE removing the PID. Failed persistence must never
    # produce exit 0 or lose the recovery handle represented by the PID record.
    if not _publish_status(runtime, status, stop_ok=stop_ok):
        clear_shutdown_request()
        return 1
    if stop_ok:
        PID_FILE.unlink(missing_ok=True)
    clear_shutdown_request()
    return 0 if stop_ok else 1


def _finish_confirmed_exit(runtime: dict, *, status: str = "stopped") -> int:
    port = runtime.get("ui_port") or 0
    host = runtime.get("ui_host") or PREFERRED_UI_HOST
    if type(port) is not int or not 0 <= port <= 65535 or host != PREFERRED_UI_HOST:
        return _finish_stop(runtime, status="process_exited_port_uncertain", stop_ok=False)
    port_released = True
    if port:
        port_released = False
        for _ in range(40):
            if not _port_in_use(host, port):
                port_released = True
                break
            time.sleep(0.25)
        print(f"Port {host}:{port} released={port_released}", flush=True)
        if not port_released:
            print(
                f"ERROR: process exited but port {host}:{port} still listening. "
                "Not claiming successful stop.",
                file=sys.stderr,
            )
            return _finish_stop(runtime, status="process_exited_port_busy", stop_ok=False)

    result = _finish_stop(runtime, status=status)
    if result == 0:
        print("Pilot stopped.")
    return result


def main() -> int:
    from pilot_exclusion import try_acquire_launch_claim
    claim, reason = try_acquire_launch_claim(
        data_root=PILOT_DATA_ROOT, blocking=False, clear_lifetime_ready=False,
    )
    if claim is None:
        print(f"REFUSING stop: lifecycle claim unavailable ({reason}). Retry shortly.",
              file=sys.stderr)
        return 3
    try:
        return _stop_under_claim()
    finally:
        claim.release()


def _stop_under_claim() -> int:
    if not PID_FILE.exists():
        runtime, err = load_runtime_record(RUNTIME_JSON)
        if (runtime is not None and (runtime.get("ok") or runtime.get("dashboard_ready")
                                    or runtime.get("launch_status") == "stopping"
                                    or (runtime.get("process_started") and not runtime.get("stop_ok")))):
            print("REFUSING stop: runtime still claims a live or stopping pilot but PID file is missing.",
                  file=sys.stderr)
            return 3
        if err and RUNTIME_JSON.exists():
            print("REFUSING stop: runtime record unusable and PID file missing.", file=sys.stderr)
            return 3
        print(f"No pilot PID file at {PID_FILE}. Nothing to stop.")
        clear_shutdown_request()
        return 0

    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        print(f"ERROR: invalid PID file {PID_FILE}", file=sys.stderr)
        return 2

    runtime, runtime_err = load_runtime_record(RUNTIME_JSON)
    if runtime_err:
        bound, berr = BoundProcess.open(pid)
        if berr == "not_found":
            if RUNTIME_JSON.exists():
                # An unreadable/invalid record may contain evidence. Preserve it
                # and refuse a successful stop until it can be reconciled.
                print("REFUSING success: process absent but runtime record unusable; retaining PID.",
                      file=sys.stderr)
                return 3
            return _finish_stop({"pid": pid}, status="process_absent")
        if bound is not None:
            bound.close()
        print(
            f"REFUSING to stop PID {pid}: {runtime_err} "
            f"(process_open={berr or 'open'}). "
            "Will not terminate without a complete identity record.",
            file=sys.stderr,
        )
        return 3

    assert runtime is not None

    # Bind OS handle FIRST — all subsequent actions use this handle.
    bound, berr = BoundProcess.open(pid)
    if berr == "not_found":
        print(f"Pilot PID {pid} is not running (OpenProcess not_found). Cleaning runtime files.")
        if type(runtime.get("pid")) is not int or runtime.get("pid") != pid:
            print("REFUSING success: absent PID does not match runtime record.", file=sys.stderr)
            return 3
        # Definite absence invalidates readiness immediately, even while we
        # check whether an unrelated listener still occupies the former port.
        if not _publish_status(runtime, "process_absent_checking_port", stop_ok=False):
            return 1
        return _finish_confirmed_exit(runtime, status="process_absent")
    if bound is None:
        print(
            f"REFUSING to stop PID {pid}: cannot establish process handle ({berr}). "
            "Uncertain ownership — not treating as absent.",
            file=sys.stderr,
        )
        return 3

    try:
        # Cross-check recorded creation time against handle before ownership verdict
        if not bound.refresh_times_match(str(runtime.get("process_create_filetime") or "")):
            print(
                f"REFUSING to stop PID {pid}: handle creation time does not match runtime "
                "(stale or reused PID).",
                file=sys.stderr,
            )
            return 3

        verdict = verify_live_ownership(pid, runtime, bound=bound)
        # verify_live_ownership may close bound on failure; re-check
        if not verdict.owned:
            print(
                f"REFUSING to stop PID {pid}: {verdict.reason}. "
                "Manual review required.",
                file=sys.stderr,
            )
            return 3

        # Prefer the bound returned/retained by verify; fall back to our handle
        action_bound = verdict.bound if verdict.bound is not None else bound
        bound = None  # ownership transferred

        token = str(runtime.get("shutdown_token") or "")
        print(
            f"Verified pilot ownership for PID {pid} via process handle. "
            "Requesting cooperative shutdown...",
            flush=True,
        )
        # Fence the prior ready observation before issuing shutdown, so a
        # failed final write cannot leave a stale successful readiness claim.
        if not _publish_status(runtime, "stopping", stop_ok=False):
            return 1
        write_shutdown_request(token)
        # Console Ctrl+C only while the bound instance is still running.
        pre_state, _ = action_bound.exit_state()
        if pre_state == "running":
            ctrl_ok, ctrl_msg = send_ctrl_c(pid)
            print(f"Cooperative Ctrl+C: ok={ctrl_ok} ({ctrl_msg})", flush=True)
        elif pre_state == "query_failed":
            print(
                "REFUSING success: cannot determine whether the bound process is still "
                "running (exit query failed).",
                file=sys.stderr,
            )
            clear_shutdown_request()
            return 3
        else:
            print("Bound process already exited before Ctrl+C.", flush=True)

        wait_rc = action_bound.wait(timeout_ms=15000)
        if wait_rc == "wait_failed":
            print(
                "REFUSING success: process wait/exit query failed after cooperative request. "
                "Not treating uncertain exit as stopped.",
                file=sys.stderr,
            )
            clear_shutdown_request()
            return 3
        if wait_rc == "timeout":
            state, _ = action_bound.exit_state()
            if state == "query_failed":
                print(
                    "REFUSING success: exit query failed while waiting for cooperative stop.",
                    file=sys.stderr,
                )
                clear_shutdown_request()
                return 3
            if state == "running":
                print(
                    "Cooperative shutdown timed out; terminating via verified process handle "
                    "(not numeric PID taskkill)...",
                    flush=True,
                )
                tok, tmsg = action_bound.terminate()
                print(f"Handle terminate: ok={tok} ({tmsg})", flush=True)
                if not tok:
                    print(
                        f"REFUSING success: safe termination could not be established ({tmsg}).",
                        file=sys.stderr,
                    )
                    clear_shutdown_request()
                    return 3
                wait_rc = action_bound.wait(timeout_ms=10000)
                if wait_rc != "exited":
                    print(
                        f"ERROR: bound process not confirmed exited after terminate "
                        f"(wait={wait_rc}). Not claiming stop_ok.",
                        file=sys.stderr,
                    )
                    clear_shutdown_request()
                    return 1
            # state == exited: fall through
        elif wait_rc != "exited":
            print(
                f"REFUSING success: unexpected wait result {wait_rc!r}.",
                file=sys.stderr,
            )
            clear_shutdown_request()
            return 3

        return _finish_confirmed_exit(runtime)
    finally:
        if bound is not None:
            bound.close()
        # action_bound closed by wait/terminate path — close if still open
        try:
            if "action_bound" in locals() and action_bound is not None:
                action_bound.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
