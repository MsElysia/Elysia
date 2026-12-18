"""Disposable filesystem regression checks; no Guardian startup or network."""
import importlib.util
import os
import stat
import subprocess
import sys
import types
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

# Load only the actual startup module, without eager package initialization.
_spec = importlib.util.spec_from_file_location(
    "contained_startup_under_test",
    Path(__file__).resolve().parents[1] / "project_guardian" / "contained_startup.py",
)
startup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(startup)


class TestStartupPrewrite(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.reset_fixture()

    def reset_fixture(self):
        # Each case uses a fresh sibling/root even when running against the
        # defective baseline, so one failed assertion cannot pollute another.
        self.case = tempfile.TemporaryDirectory(dir=self.temp.name)
        self.addCleanup(self.case.cleanup)
        self.root = Path(self.case.name) / "root"
        self.root.mkdir()
        self.sibling = Path(self.case.name) / "sibling"
        self.sibling.mkdir()
        (self.sibling / "sentinel").write_text("unchanged", encoding="utf-8")

    def snapshot(self, root):
        result = {}
        for p in root.rglob("*"):
            st = p.lstat()
            result[str(p.relative_to(root))] = (
                st.st_mode, st.st_size, st.st_mtime_ns,
                os.readlink(p) if p.is_symlink() else
                p.read_bytes() if stat.S_ISREG(st.st_mode) else None,
            )
        return result

    def reject_without_writes(self, *, start=False):
        before = self.snapshot(self.sibling)
        root_before = self.snapshot(self.root)
        fn = startup.start_contained_guardian if start else startup.build_contained_startup_config
        with self.assertRaises(startup.ContainedStartupError):
            fn(self.root)
        self.assertEqual(self.snapshot(self.sibling), before)
        self.assertEqual(self.snapshot(self.root), root_before)

    def link(self, dest, target, *, directory=False):
        try:
            dest.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink fixture unavailable: {exc}")

    def test_redirected_directories(self):
        for rel in ("memory", "data", "REPORTS", "TASKS", "MUTATIONS", "memory/snapshots"):
            with self.subTest(rel=rel):
                self.reset_fixture()
                dest = self.root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                self.link(dest, self.sibling, directory=True)
                try:
                    self.reject_without_writes()
                finally:
                    dest.unlink()

    def test_start_wrapper_rejects_before_core_import(self):
        self.link(self.root / "memory", self.sibling, directory=True)
        init = Mock(side_effect=AssertionError("Core must not initialize"))
        singleton = types.ModuleType("project_guardian.guardian_singleton")
        singleton.reset_singleton = Mock()
        guardian = types.ModuleType("elysia_sub_guardian")
        guardian.init_guardian_core = init
        with patch.dict(sys.modules, {
            "project_guardian.guardian_singleton": singleton,
            "elysia_sub_guardian": guardian,
        }), patch.dict(os.environ, clear=False):
            self.reject_without_writes(start=True)
            init.assert_not_called()
            singleton.reset_singleton.assert_not_called()

    def test_dangling_and_existing_file_links(self):
        for rel in ("memory/guardian_memory.json", "CONTROL.md",
                    "data/enhanced_trust.json", "data/enhanced_tasks.json",
                    "data/elysia_timeline.db", "data/prompt_evolver.json",
                    "data/trust_policies.json", "data/trust_audit_log.json",
                    "data/escalation_queue.json", "data/eai_lineage_registry.json",
                    "data/eai_assessments.jsonl", "data/eai_alert_state.json",
                    "data/guardian.json", "data/guardian_rebuild.log",
                    "REPORTS/approval_store.json", "REPORTS/review_queue.jsonl"):
            for target in (self.sibling / "missing", self.sibling / "sentinel"):
                with self.subTest(rel=rel, target=target.name):
                    self.reset_fixture()
                    dest = self.root / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    self.link(dest, target)
                    try:
                        self.reject_without_writes()
                    finally:
                        dest.unlink()

    def test_root_link_is_not_admitted(self):
        alias = self.root.parent / "alias"
        self.link(alias, self.sibling, directory=True)
        before = self.snapshot(self.sibling)
        with self.assertRaises(startup.ContainedStartupError):
            startup.build_contained_startup_config(alias)
        self.assertEqual(self.snapshot(self.sibling), before)

    @unittest.skipUnless(os.name == "nt", "native Windows junction fixture")
    def test_windows_junction(self):
        dest = self.root / "memory"
        completed = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(dest), str(self.sibling)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        try:
            self.reject_without_writes()
        finally:
            dest.rmdir()

    def test_internal_link_is_not_admitted(self):
        target = self.root / "ordinary"
        target.mkdir()
        self.link(self.root / "data", target, directory=True)
        self.reject_without_writes()

    def test_wrong_path_types(self):
        for rel, as_dir in (("data", False), ("CONTROL.md", True),
                            ("data/elysia_timeline.db", True)):
            with self.subTest(rel=rel):
                self.reset_fixture()
                dest = self.root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if as_dir:
                    dest.mkdir()
                else:
                    dest.write_text("x", encoding="utf-8")
                try:
                    self.reject_without_writes()
                finally:
                    dest.rmdir() if as_dir else dest.unlink()

    def test_hardlinked_durable_file(self):
        dest = self.root / "CONTROL.md"
        try:
            os.link(self.sibling / "sentinel", dest)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"hardlink fixture unavailable: {exc}")
        self.reject_without_writes()

    def test_windows_reparse_attribute_and_failed_inspection(self):
        dest = self.root / "data"
        dest.mkdir()
        original = Path.lstat
        for fail in (False, True):
            def inspect(p, *args, **kwargs):
                value = original(p, *args, **kwargs)
                if p == dest:
                    if fail:
                        raise PermissionError("synthetic inspection failure")
                    class Reparse:
                        st_mode = value.st_mode
                        st_file_attributes = 0x400
                    return Reparse()
                return value
            with self.subTest(fail=fail):
                before = self.snapshot(self.root)
                with patch.object(Path, "lstat", inspect):
                    with self.assertRaises(startup.ContainedStartupError):
                        startup.build_contained_startup_config(self.root)
                self.assertEqual(self.snapshot(self.root), before)

    def test_ordinary_empty_missing_and_reopen(self):
        for root in (self.root, self.root / "new"):
            cfg = startup.build_contained_startup_config(root)
            memory = Path(cfg["memory_filepath"])
            control = Path(cfg["control_path"])
            self.assertEqual(memory.read_text(encoding="utf-8"), "[]")
            self.assertTrue(control.is_file())
            memory.write_text('[{"fixture": true}]', encoding="utf-8")
            control.write_text("keep me", encoding="utf-8")
            before = self.snapshot(root)
            self.assertEqual(startup.build_contained_startup_config(root), cfg)
            self.assertEqual(self.snapshot(root), before)
            for key in ("enable_vector_memory", "use_external_storage",
                        "start_background_workers"):
                self.assertFalse(cfg[key])
            self.assertFalse(cfg["autonomy_config"]["enabled"])
            self.assertFalse(cfg["auto_learning"]["enabled"])


if __name__ == "__main__":
    unittest.main()
