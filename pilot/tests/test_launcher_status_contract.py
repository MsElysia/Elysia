"""Disposable launcher tests with synthetic process and listener boundaries."""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PILOT = Path(__file__).resolve().parents[1]
ROOT = PILOT.parent
sys.path[:0] = [str(PILOT), str(ROOT)]


class _ImportOnlyDLL:
    def __getattr__(self, name):
        fn = Mock(side_effect=AssertionError(f"unexpected native call: {name}"))
        setattr(self, name, fn)
        return fn


def _load_modules():
    # Linux developer runners cannot import Windows DLLs. Only import-time
    # symbols are supplied; native operations must be replaced by test controls.
    if sys.platform == "win32":
        import launch_verified_pilot as launcher
        import pilot_exclusion as exclusion
        import pilot_winprocess as winprocess
    else:
        with patch.object(ctypes, "WinDLL", create=True, return_value=_ImportOnlyDLL()):
            import launch_verified_pilot as launcher
            import pilot_exclusion as exclusion
            import pilot_winprocess as winprocess
    return launcher, exclusion, winprocess


class _RawByteRangeSimulator:
    """Model the CRT locking call at the OS descriptor offset, not file.tell()."""
    LK_LOCK, LK_NBLCK, LK_UNLCK = 1, 2, 3

    def __init__(self):
        self.locks = {}
        self.offsets = []

    def locking(self, fd, mode, length):
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        info = os.fstat(fd)
        key = (info.st_dev, info.st_ino, pos, length)
        self.offsets.append(pos)
        if mode == self.LK_UNLCK:
            if self.locks.get(key) != fd:
                raise OSError("unlock not owned")
            del self.locks[key]
        else:
            if key in self.locks:
                raise OSError("byte already locked")
            self.locks[key] = fd


class TestLauncherStatusContract(unittest.TestCase):
    def setUp(self):
        self.launch, self.excl, self.win = _load_modules()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.runtime = self.tmp / "runtime" / "pilot.runtime.json"
        self.pid = self.tmp / "runtime" / "pilot.pid"
        self.python = Path(sys.executable)
        self.entry = ROOT / "scripts" / "start_contained_browser_memory.py"
        for name, value in {
            "PILOT_DATA_ROOT": self.tmp, "PILOT_SOURCE_ROOT": ROOT,
            "PILOT_PYTHON": self.python, "RUNTIME_DIR": self.runtime.parent,
            "RUNTIME_JSON": self.runtime, "PID_FILE": self.pid,
            "INBOX_DIR": self.tmp / "inbox", "LAUNCH_LOG": self.tmp / "logs" / "launch.log",
        }.items():
            self.stack.enter_context(patch.object(self.launch, name, value))
        self.stack.enter_context(patch.object(self.launch, "_optional_startup_sync_check"))
        self.stack.enter_context(patch.object(self.launch, "_choose_port", return_value=5065))
        self.stack.enter_context(patch.object(self.launch, "read_delivery_identity",
            return_value={"delivery_commit": "a" * 40, "delivery_status": "clean",
                          "exact_verified_delivery": True}))
        self.stack.enter_context(patch.object(self.launch, "expected_entry_path", return_value=self.entry))
        self.real_acquire_claim = self.excl.try_acquire_launch_claim
        self.real_claim_is_held = self.excl.launch_claim_is_held
        self.claim, self.hold = Mock(), Mock()
        self.stack.enter_context(patch.object(self.excl, "try_acquire_launch_claim",
                                              return_value=(self.claim, "acquired")))
        self.stack.enter_context(patch.object(self.excl, "writer_exclusion_status",
                                              return_value={"safe_to_write": True, "hold": self.hold}))
        self.stack.enter_context(patch.object(self.excl, "wait_for_lifetime_ready", return_value=True))
        self.stack.enter_context(patch.object(self.excl, "launch_claim_is_held", return_value=False))
        inbox = types.ModuleType("inbox_import")
        inbox.scan_inbox_to_memory = Mock(return_value={
            "scanned": 0, "imported": 0, "duplicates": 0, "rejected": 0, "inbox_dir": str(self.tmp)})
        self.stack.enter_context(patch.dict(sys.modules, {"inbox_import": inbox}))
        self.proc = Mock(pid=424242, returncode=None)
        self.proc.poll.return_value = None
        self.popen = self.stack.enter_context(patch.object(self.launch.subprocess, "Popen", return_value=self.proc))
        self.bound = Mock(create_filetime="12345", image_path=str(self.python))
        self.bound.is_still_running.return_value = True
        self.bound.refresh_times_match.return_value = True
        self.stack.enter_context(patch.object(self.win.BoundProcess, "open", return_value=(self.bound, "")))
        self.snap = Mock(pid=424242, create_filetime="12345", executable=str(self.python),
                         command_line="synthetic command line")
        self.stack.enter_context(patch.object(self.launch, "query_process_snapshot", return_value=self.snap))
        self.stack.enter_context(patch.object(self.launch, "verify_live_ownership",
                                               return_value=Mock(owned=True, bound=self.bound)))
        self.stack.enter_context(patch.object(self.launch.time, "sleep"))
        self.open_browser = self.stack.enter_context(patch.object(self.launch.os, "startfile", create=True))
        self.stdout = self.stack.enter_context(contextlib.redirect_stdout(__import__("io").StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(__import__("io").StringIO()))

    def test_runtime_is_not_successful_before_readiness(self):
        def port_probe(*args):
            record = json.loads(self.runtime.read_text())
            self.assertFalse(record["ok"])
            self.assertFalse(record["dashboard_ready"])
            self.assertTrue(record["process_started"])
            self.assertEqual(record["launch_status"], "waiting_for_dashboard")
            self.claim.release.assert_not_called()
            return None
        with patch.object(self.launch, "_dashboard_attempt", side_effect=port_probe):
            self.assertEqual(self.launch.main(), 1)
        record = json.loads(self.runtime.read_text())
        self.assertFalse(record["ok"])
        self.assertEqual(record["launch_status"], "readiness_timeout")
        self.open_browser.assert_not_called()

    def test_matching_dashboard_success_persists_after_proof(self):
        def port_probe(*args):
            self.assertFalse(json.loads(self.runtime.read_text())["ok"])
            return "a" * 32
        with patch.object(self.launch, "_dashboard_attempt", side_effect=port_probe) as probe, patch.object(
            self.excl, "find_conflicting_listener", return_value={"pid": 424242, "port": 5065}
        ) as owner:
            self.assertEqual(self.launch.main(), 0)
        self.assertEqual(probe.call_count, 2)
        owner.assert_called_once_with(entry=self.entry, data_root=self.tmp, host="127.0.0.1", target_port=5065)
        record = json.loads(self.runtime.read_text())
        self.assertTrue(record["ok"] and record["dashboard_ready"] and record["process_started"])
        self.claim.release.assert_called_once()
        self.assertEqual(record["launch_status"], "ready")
        self.assertNotIn(record["shutdown_token"], self.stdout.getvalue())
        self.open_browser.assert_called_once()

    def test_unrelated_listener_never_succeeds(self):
        with patch.object(self.launch, "_dashboard_attempt", return_value="a" * 32), patch.object(
            self.excl, "find_conflicting_listener", return_value={"pid": 999, "port": 5065}
        ):
            self.assertEqual(self.launch.main(), 1)
        self.assertFalse(json.loads(self.runtime.read_text())["ok"])
        self.open_browser.assert_not_called()
        self.proc.terminate.assert_not_called()

    def test_process_exit_before_ready_persists_failure(self):
        def exited(*args):
            self.proc.poll.return_value = 7
            self.proc.returncode = 7
            return None
        with patch.object(self.launch, "_dashboard_attempt", side_effect=exited):
            self.assertEqual(self.launch.main(), 1)
        record = json.loads(self.runtime.read_text())
        self.assertFalse(record["ok"])
        self.assertEqual(record["launch_status"], "process_exited")
        self.open_browser.assert_not_called()

    def test_already_owned_not_ready_does_not_spawn_or_claim_success(self):
        self.runtime.parent.mkdir()
        self.pid.write_text("424242")
        self.runtime.write_text(json.dumps({"ok": True, "pid": 424242, "ui_host": "127.0.0.1",
                                              "ui_port": 5065, "process_create_filetime": "12345"}))
        with patch.object(self.launch, "_dashboard_attempt", return_value=None):
            self.assertEqual(self.launch.main(), 1)
        record = json.loads(self.runtime.read_text())
        self.assertFalse(record["ok"])
        self.assertEqual(record["launch_status"], "owned_process_not_ready")
        self.popen.assert_not_called()
        self.open_browser.assert_not_called()

    def test_matching_existing_process_revalidates(self):
        self.runtime.parent.mkdir()
        self.pid.write_text("424242")
        self.runtime.write_text(json.dumps({"ok": False, "pid": 424242, "ui_host": "127.0.0.1",
                                              "ui_port": 5065, "process_create_filetime": "12345"}))
        with patch.object(self.launch, "_dashboard_attempt", return_value="a"*32), patch.object(
            self.excl, "find_conflicting_listener", return_value={"pid": 424242, "port": 5065}
        ):
            self.assertEqual(self.launch.main(), 0)
        self.assertTrue(json.loads(self.runtime.read_text())["ok"])
        self.popen.assert_not_called()

    def test_marker_change_or_uncertain_owner_never_ready(self):
        runtime = {"pid": 424242, "ui_host": "127.0.0.1", "ui_port": 5065,
                   "process_create_filetime": "12345"}
        with patch.object(self.launch, "_dashboard_attempt", side_effect=["a"*32, "b"*32]), patch.object(
            self.excl, "find_conflicting_listener", return_value={"pid": 424242, "port": 5065}
        ):
            self.assertFalse(self.launch._matching_dashboard_ready(runtime))
        with patch.object(self.launch, "_dashboard_attempt", return_value="a"*32), patch.object(
            self.excl, "find_conflicting_listener", return_value={"uncertain": True}
        ):
            self.assertFalse(self.launch._matching_dashboard_ready(runtime))

    def test_http_probe_requires_valid_attempt_and_local_target(self):
        conn = Mock()
        response = conn.getresponse.return_value
        response.status = 200
        response.getheader.return_value = "a" * 32
        with patch.object(self.launch.http.client, "HTTPConnection", return_value=conn) as create:
            self.assertIsNone(self.launch._dashboard_attempt("example.invalid", 5065))
            create.assert_not_called()
            self.assertEqual(self.launch._dashboard_attempt("127.0.0.1", 5065), "a"*32)
            conn.request.assert_called_once_with("GET", "/api/ping", headers={
                "X-Elysia-Readiness-Probe": "1", "Connection": "close"})
            for marker in (None, "bad", "x"*32):
                response.getheader.return_value = marker
                self.assertIsNone(self.launch._dashboard_attempt("127.0.0.1", 5065))
            response.status = 503
            response.getheader.return_value = "a"*32
            self.assertIsNone(self.launch._dashboard_attempt("127.0.0.1", 5065))

    def test_targeted_listener_parser_refuses_ambiguous_or_wrong_port(self):
        row = {"Pid": 424242, "Port": 5065, "CommandLine": "synthetic", "Name": "python"}
        args = dict(entry=self.entry, data_root=self.tmp, host="127.0.0.1", target_port=5065)
        with patch.object(self.excl, "_cmdline_matches_pilot", return_value=True), patch.object(
            self.excl.subprocess, "run", return_value=Mock(returncode=0, stderr="", stdout=json.dumps(row))
        ) as run:
            self.assertEqual(self.excl.find_conflicting_listener(**args)["pid"], 424242)
            self.assertIn("$_.LocalPort -eq 5065", run.call_args.args[0][-1])
            run.return_value.stdout = json.dumps(row) + "\n" + json.dumps({**row, "Pid": 999})
            self.assertTrue(self.excl.find_conflicting_listener(**args)["uncertain"])
            run.return_value.stdout = json.dumps({**row, "Port": 5066})
            self.assertTrue(self.excl.find_conflicting_listener(**args)["uncertain"])
            self.assertTrue(self.excl.find_conflicting_listener(**{**args, "host": "example.invalid"})["uncertain"])

    def test_unverified_identity_never_enters_readiness_poll(self):
        with patch.object(self.launch, "_owned_process", return_value=False), patch.object(
            self.launch, "_dashboard_attempt"
        ) as probe:
            self.assertEqual(self.launch.main(), 1)
        self.assertEqual(json.loads(self.runtime.read_text())["launch_status"], "identity_unverified")
        self.assertFalse(json.loads(self.runtime.read_text())["ok"])
        probe.assert_not_called()
        self.proc.terminate.assert_called_once()
        self.claim.release.assert_called_once()

    def test_spawn_failure_leaves_not_ready_and_releases_both_holds(self):
        self.popen.side_effect = OSError("synthetic spawn failure")
        with self.assertRaises(OSError):
            self.launch.main()
        record = json.loads(self.runtime.read_text())
        self.assertEqual(record["launch_status"], "spawn_failed")
        self.assertFalse(record["ok"])
        self.hold.release.assert_called_once()
        self.claim.release.assert_called_once()

    def test_concurrent_owned_observer_does_not_overwrite_active_claim(self):
        self.runtime.parent.mkdir()
        self.pid.write_text("424242")
        record = {"ok": False, "pid": 424242, "ui_host": "127.0.0.1",
                  "ui_port": 5065, "process_create_filetime": "12345",
                  "launch_status": "waiting_for_dashboard"}
        self.runtime.write_text(json.dumps(record))
        with patch.object(self.excl, "try_acquire_launch_claim", return_value=(None, "busy")), patch.object(
            self.launch, "_dashboard_attempt", return_value=None
        ) as probe:
            self.assertEqual(self.launch.main(), 3)
            probe.assert_not_called()
        self.assertEqual(json.loads(self.runtime.read_text()), record)
        self.popen.assert_not_called()

    def test_confirmed_process_exit_invalidates_ready_status_even_if_port_busy(self):
        import stop_verified_pilot as stop
        self.runtime.parent.mkdir()
        self.pid.write_text("424242")
        for port_busy in (False, True):
            with self.subTest(port_busy=port_busy):
                self.pid.write_text("424242")
                self.runtime.write_text(json.dumps({
                    "ok": True, "dashboard_ready": True, "pid": 424242,
                    "process_create_filetime": "12345", "shutdown_token": "synthetic-only",
                    "ui_host": "127.0.0.1", "ui_port": 5065,
                }))
                self.bound.exit_state.return_value = ("running", None)
                self.bound.wait.return_value = "exited"
                with contextlib.ExitStack() as stack:
                    for name, value in {
                        "PID_FILE": self.pid, "RUNTIME_JSON": self.runtime,
                        "PILOT_DATA_ROOT": self.tmp,
                        "verify_live_ownership": Mock(owned=True, bound=self.bound),
                        "send_ctrl_c": Mock(return_value=(True, "synthetic")),
                        "write_shutdown_request": Mock(), "clear_shutdown_request": Mock(),
                        "_port_in_use": Mock(return_value=port_busy),
                    }.items():
                        if name == "verify_live_ownership":
                            value = Mock(return_value=value)
                        stack.enter_context(patch.object(stop, name, value))
                    self.assertEqual(stop.main(), 1 if port_busy else 0)
                record = json.loads(self.runtime.read_text())
                self.assertFalse(record["ok"] or record["dashboard_ready"])
                self.assertEqual(record["stop_ok"], not port_busy)
                self.assertEqual(record["launch_status"],
                                 "process_exited_port_busy" if port_busy else "stopped")


    def _seed_owned_ready(self):
        self.runtime.parent.mkdir(exist_ok=True)
        self.pid.write_text("424242")
        record = {"ok": True, "dashboard_ready": True, "pid": 424242,
                  "ui_host": "127.0.0.1", "ui_port": 5065,
                  "process_create_filetime": "12345", "shutdown_token": "synthetic-only"}
        self.runtime.write_text(json.dumps(record))
        return record

    @contextlib.contextmanager
    def _stop_controls(self, *, absent=False):
        import stop_verified_pilot as stop
        self.bound.exit_state.return_value = ("running", None)
        self.bound.wait.return_value = "exited"
        with contextlib.ExitStack() as stack:
            for name, value in {
                "PID_FILE": self.pid, "RUNTIME_JSON": self.runtime,
                "verify_live_ownership": Mock(return_value=Mock(owned=True, bound=self.bound)),
                "send_ctrl_c": Mock(return_value=(True, "synthetic")),
                "write_shutdown_request": Mock(), "clear_shutdown_request": Mock(),
                "_port_in_use": Mock(return_value=False),
            }.items():
                stack.enter_context(patch.object(stop, name, value))
            if hasattr(stop, "PILOT_DATA_ROOT"):
                stack.enter_context(patch.object(stop, "PILOT_DATA_ROOT", self.tmp))
            if absent:
                stack.enter_context(patch.object(stop.BoundProcess, "open", return_value=(None, "not_found")))
            yield stop

    def test_definite_absence_invalidates_ready_before_pid_removal(self):
        self._seed_owned_ready()
        with self._stop_controls(absent=True) as stop:
            def check_port(*args):
                rec = json.loads(self.runtime.read_text())
                self.assertFalse(rec["ok"] or rec["dashboard_ready"])
                self.assertTrue(self.pid.exists())
                return False
            stop._port_in_use.side_effect = check_port
            self.assertEqual(stop.main(), 0)
        record = json.loads(self.runtime.read_text())
        self.assertFalse(record["ok"] or record["dashboard_ready"])
        self.assertFalse(self.pid.exists())

    def test_existing_owner_and_stop_share_exclusive_claim(self):
        self._seed_owned_ready()
        # Simulate a single non-reentrant cross-process claim. A nested STOP
        # attempts to run precisely between readiness proof and publication.
        held = False
        claim = Mock()
        def release():
            nonlocal held
            held = False
        claim.release.side_effect = release
        def acquire(**kwargs):
            nonlocal held
            if held:
                return None, "busy"
            held = True
            return claim, "acquired"
        stop_codes = []
        with self._stop_controls() as stop, patch.object(
                self.excl, "try_acquire_launch_claim", side_effect=acquire):
            def probe(runtime):
                stop_codes.append(stop.main())
                return True
            with patch.object(self.launch, "_matching_dashboard_ready", side_effect=probe):
                self.assertEqual(self.launch.main(), 0)
            self.assertEqual(stop_codes, [3])
            self.assertTrue(self.pid.exists())
            self.assertEqual(stop.main(), 0)
        self.assertFalse(json.loads(self.runtime.read_text())["dashboard_ready"])
        self.assertFalse(self.pid.exists())

    def test_stop_claim_blocks_existing_owner_launch_before_probe(self):
        self._seed_owned_ready()
        held = False
        claim = Mock()
        def release():
            nonlocal held
            held = False
        claim.release.side_effect = release
        def acquire(**kwargs):
            nonlocal held
            if held:
                return None, "busy"
            held = True
            return claim, "acquired"
        with self._stop_controls() as stop, patch.object(
                self.excl, "try_acquire_launch_claim", side_effect=acquire), patch.object(
                self.launch, "_matching_dashboard_ready") as probe:
            def during_shutdown(token):
                self.assertEqual(self.launch.main(), 3)
            stop.write_shutdown_request.side_effect = during_shutdown
            self.assertEqual(stop.main(), 0)
        probe.assert_not_called()
        self.popen.assert_not_called()
        self.assertFalse(json.loads(self.runtime.read_text())["dashboard_ready"])

    def test_absent_persistence_failure_retains_pid_for_retry(self):
        original = self._seed_owned_ready()
        with self._stop_controls(absent=True) as stop, patch.object(
                stop, "write_runtime_record", side_effect=OSError("synthetic write failure")):
            self.assertEqual(stop.main(), 1)
        self.assertTrue(self.pid.exists())
        self.assertEqual(json.loads(self.runtime.read_text()), original)

    def test_final_stop_persistence_failure_leaves_prior_ready_invalidated(self):
        self._seed_owned_ready()
        with self._stop_controls() as stop:
            actual = stop.write_runtime_record
            def write(path, rec):
                if rec.get("stop_ok"):
                    raise OSError("synthetic final failure")
                actual(path, rec)
            with patch.object(stop, "write_runtime_record", side_effect=write):
                self.assertEqual(stop.main(), 1)
        self.assertTrue(self.pid.exists())
        self.assertFalse(json.loads(self.runtime.read_text())["dashboard_ready"])
        self.assertEqual(json.loads(self.runtime.read_text())["launch_status"], "stopping")

    def test_pre_stop_persistence_failure_does_not_send_shutdown(self):
        self._seed_owned_ready()
        with self._stop_controls() as stop, patch.object(
                stop, "write_runtime_record", side_effect=OSError("synthetic")):
            self.assertEqual(stop.main(), 1)
            stop.write_shutdown_request.assert_not_called()
            stop.send_ctrl_c.assert_not_called()
        self.assertTrue(self.pid.exists())

    def test_absent_process_port_busy_remains_unsuccessful_on_retry(self):
        self._seed_owned_ready()
        with self._stop_controls(absent=True) as stop:
            stop._port_in_use.return_value = True
            self.assertEqual(stop.main(), 1)
            self.assertTrue(self.pid.exists())
            record = json.loads(self.runtime.read_text())
            self.assertFalse(record["ok"] or record["dashboard_ready"] or record["stop_ok"])
            stop._port_in_use.return_value = False
            self.assertEqual(stop.main(), 0)
        self.assertFalse(self.pid.exists())

    def test_absent_mismatched_runtime_does_not_overwrite_record(self):
        record = self._seed_owned_ready()
        record["pid"] = 999999
        self.runtime.write_text(json.dumps(record))
        with self._stop_controls(absent=True) as stop:
            self.assertEqual(stop.main(), 3)
        self.assertEqual(json.loads(self.runtime.read_text()), record)
        self.assertTrue(self.pid.exists())

    def test_existing_owner_cannot_revive_unresolved_stop_record(self):
        record = self._seed_owned_ready()
        record.update(ok=False, dashboard_ready=False, stop_ok=False, launch_status="stopping")
        self.runtime.write_text(json.dumps(record))
        with patch.object(self.launch, "_matching_dashboard_ready", return_value=True) as probe:
            self.assertEqual(self.launch.main(), 1)
        probe.assert_not_called()
        self.assertEqual(json.loads(self.runtime.read_text()), record)
        self.claim.release.assert_called_once()
        self.popen.assert_not_called()

    def test_existing_owner_write_failure_does_not_return_success_and_releases_claim(self):
        self._seed_owned_ready()
        with patch.object(self.launch, "_matching_dashboard_ready", return_value=True), patch.object(
                self.launch, "write_runtime_record", side_effect=OSError("synthetic write failure")):
            with self.assertRaises(OSError):
                self.launch.main()
        self.claim.release.assert_called_once()
        self.popen.assert_not_called()

    def test_no_pid_with_ready_record_refuses_success(self):
        self._seed_owned_ready()
        self.pid.unlink()
        with self._stop_controls() as stop:
            self.assertEqual(stop.main(), 3)
            stop.send_ctrl_c.assert_not_called()

    def test_claim_preserves_lifetime_marker_and_lock_path(self):
        # Synthetic byte-lock implementation, no native or other process action.
        import types
        self.runtime.parent.mkdir(exist_ok=True)
        marker = self.excl.lifetime_ready_path(self.tmp)
        marker.write_text("ready:424242")
        fake_msvcrt = types.SimpleNamespace(LK_LOCK=1, LK_NBLCK=2, LK_UNLCK=3,
                                          locking=Mock())
        with patch.dict(sys.modules, {"msvcrt": fake_msvcrt}):
            claim, _ = self.real_acquire_claim(
                data_root=self.tmp, clear_lifetime_ready=False)
            self.assertIsNotNone(claim)
            self.assertTrue(marker.exists())
            claim.release()
            self.assertTrue(self.excl.launch_claim_path(self.tmp).exists())
            self.assertFalse(self.real_claim_is_held(self.tmp))
        self.assertTrue(marker.exists())

    def test_actual_claim_helpers_contend_at_same_raw_byte_after_reacquire(self):
        self.runtime.parent.mkdir(exist_ok=True)
        sim = _RawByteRangeSimulator()
        with patch.dict(sys.modules, {"msvcrt": sim}):
            claim, _ = self.real_acquire_claim(data_root=self.tmp, clear_lifetime_ready=False)
            self.assertIsNotNone(claim)
            try:
                self.assertTrue(self.real_claim_is_held(self.tmp))
                other, _ = self.real_acquire_claim(data_root=self.tmp, clear_lifetime_ready=False)
                if other:
                    other.release()
                self.assertIsNone(other)
            finally:
                claim.release()
            self.assertFalse(self.real_claim_is_held(self.tmp))
            claim, _ = self.real_acquire_claim(data_root=self.tmp, clear_lifetime_ready=False)
            self.assertIsNotNone(claim)
            try:
                self.assertTrue(self.real_claim_is_held(self.tmp))
            finally:
                claim.release()
            self.assertFalse(self.real_claim_is_held(self.tmp))
        self.assertEqual(set(sim.offsets), {0})
        self.assertEqual(sim.locks, {})

    def test_actual_claim_boundary_blocks_stop_during_existing_owner_probe(self):
        self._seed_owned_ready()
        sim = _RawByteRangeSimulator()
        codes = []
        with patch.dict(sys.modules, {"msvcrt": sim}), patch.object(
            self.excl, "try_acquire_launch_claim", side_effect=self.real_acquire_claim
        ), self._stop_controls() as stop:
            def probe(runtime):
                codes.append(stop.main())
                return True
            with patch.object(self.launch, "_matching_dashboard_ready", side_effect=probe):
                self.assertEqual(self.launch.main(), 0)
            self.assertEqual(codes, [3])
            self.assertTrue(self.pid.exists())
            self.assertEqual(stop.main(), 0)
        self.assertFalse(json.loads(self.runtime.read_text())["dashboard_ready"])
        self.assertEqual(sim.locks, {})
        self.assertEqual(set(sim.offsets), {0})

    def test_relaunch_failed_invalidation_keeps_stale_pid_for_stop_retry(self):
        prior = self._seed_owned_ready()
        with patch.object(self.launch, "_already_running", return_value=False), patch.object(
            self.launch, "write_runtime_record", side_effect=OSError("synthetic replace failure")
        ):
            with self.assertRaises(OSError):
                self.launch.main()
        self.popen.assert_not_called()
        self.assertTrue(self.pid.exists())
        self.assertEqual(json.loads(self.runtime.read_text()), prior)
        with self._stop_controls(absent=True) as stop:
            self.assertEqual(stop.main(), 0)
        self.assertFalse(self.pid.exists())
        self.assertFalse(json.loads(self.runtime.read_text())["dashboard_ready"])

    def test_actual_claim_boundary_blocks_launch_during_stop(self):
        self._seed_owned_ready()
        sim = _RawByteRangeSimulator()
        with patch.dict(sys.modules, {"msvcrt": sim}), patch.object(
            self.excl, "try_acquire_launch_claim", side_effect=self.real_acquire_claim
        ), self._stop_controls() as stop, patch.object(
            self.launch, "_matching_dashboard_ready") as probe:
            def during_shutdown(token):
                self.assertEqual(self.launch.main(), 3)
                self.assertTrue(self.real_claim_is_held(self.tmp))
            stop.write_shutdown_request.side_effect = during_shutdown
            self.assertEqual(stop.main(), 0)
        probe.assert_not_called()
        self.popen.assert_not_called()
        self.assertFalse(self.pid.exists())
        self.assertFalse(json.loads(self.runtime.read_text())["dashboard_ready"])
        self.assertEqual(set(sim.offsets), {0})
        self.assertEqual(sim.locks, {})

    def test_raw_claim_handles_existing_files_of_various_lengths(self):
        self.runtime.parent.mkdir(exist_ok=True)
        path = self.excl.launch_claim_path(self.tmp)
        for data in (b"", b"x", b"claim", b"old claim contents"):
            with self.subTest(data=data):
                path.write_bytes(data)
                sim = _RawByteRangeSimulator()
                with patch.dict(sys.modules, {"msvcrt": sim}):
                    for _ in range(2):
                        claim, _ = self.real_acquire_claim(data_root=self.tmp, clear_lifetime_ready=False)
                        self.assertIsNotNone(claim)
                        try:
                            self.assertTrue(self.real_claim_is_held(self.tmp))
                            other, _ = self.real_acquire_claim(data_root=self.tmp, clear_lifetime_ready=False)
                            self.assertIsNone(other)
                        finally:
                            claim.release()
                        self.assertFalse(self.real_claim_is_held(self.tmp))
                self.assertEqual(set(sim.offsets), {0})
                self.assertEqual(sim.locks, {})
                if data:
                    self.assertEqual(path.read_bytes(), data)

    def test_relaunch_pid_unlink_failure_retains_invalidated_identity(self):
        prior = self._seed_owned_ready()
        actual_unlink = Path.unlink
        def unlink(path, *args, **kwargs):
            if path == self.pid:
                rec = json.loads(self.runtime.read_text())
                self.assertFalse(rec["ok"] or rec["dashboard_ready"])
                self.assertEqual(rec["pid"], prior["pid"])
                self.assertEqual(rec["process_create_filetime"], prior["process_create_filetime"])
                raise OSError("synthetic PID cleanup failure")
            return actual_unlink(path, *args, **kwargs)
        with patch.object(self.launch, "_already_running", return_value=False), patch.object(
            Path, "unlink", new=unlink
        ):
            with self.assertRaises(OSError):
                self.launch.main()
        self.assertTrue(self.pid.exists())
        self.popen.assert_not_called()
        with self._stop_controls(absent=True) as stop:
            self.assertEqual(stop.main(), 0)
        self.assertFalse(self.pid.exists())

    def test_relaunch_second_status_failure_after_pid_removal_not_ready(self):
        self._seed_owned_ready()
        actual = self.launch.write_runtime_record
        def record(path, runtime):
            if runtime["launch_status"] == "launching":
                self.assertFalse(self.pid.exists())
                raise OSError("synthetic second status failure")
            actual(path, runtime)
        with patch.object(self.launch, "_already_running", return_value=False), patch.object(
            self.launch, "write_runtime_record", side_effect=record
        ):
            with self.assertRaises(OSError):
                self.launch.main()
        self.popen.assert_not_called()
        self.assertFalse(self.pid.exists())
        rec = json.loads(self.runtime.read_text())
        self.assertFalse(rec["ok"] or rec["dashboard_ready"])
        self.assertEqual(rec["launch_status"], "previous_process_invalidated")
        with self._stop_controls(absent=True) as stop:
            self.assertEqual(stop.main(), 0)

    def test_cli_identity_uses_current_observation_or_unknown(self):
        from scripts import start_contained_browser_memory as cli
        import pilot_identity as identity
        with patch.dict(sys.modules, {"pilot.pilot_identity": identity}), patch.object(
            identity, "_GIT_RUNNER", side_effect=[
                Mock(returncode=0, stdout="b"*40, stderr=""),
                Mock(returncode=0, stdout="", stderr=""),
            ]
        ):
            observed = cli._cli_delivery_identity()
        self.assertEqual(observed["delivery_commit"], "b"*40)
        self.assertTrue(observed["exact_verified_delivery"])
        with patch.dict(sys.modules, {"pilot.pilot_identity": identity}), patch.object(
            identity, "_GIT_RUNNER", side_effect=OSError("synthetic unavailable")
        ):
            observed = cli._cli_delivery_identity()
        self.assertIsNone(observed["delivery_commit"])
        self.assertFalse(observed["exact_verified_delivery"])
        self.assertEqual(observed["delivery_status"], "git_unavailable")
        source = (ROOT / "scripts" / "start_contained_browser_memory.py").read_text()
        self.assertNotIn("c7f6ad1", source)
        self.assertNotIn("dff2ead", source)


if __name__ == "__main__":
    unittest.main()
