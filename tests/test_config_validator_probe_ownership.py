"""Disposable stdlib regressions for startup probe ownership, no live core."""
import ast
import importlib.util
import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from urllib.request import url2pathname

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "project_guardian" / (name + ".py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validator_module = load("config_validator")
startup = load("contained_startup")
Validator = validator_module.ConfigValidator


def core_validation():
    """Compile only the actual caller, avoiding imports/initialization of Core."""
    source = (ROOT / "project_guardian" / "core.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    core = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GuardianCore")
    method = next(n for n in core.body if isinstance(n, ast.FunctionDef)
                  and n.name == "_validate_configuration")
    ns = {"ConfigValidator": Validator, "Path": Path, "logger": logging.getLogger(__name__)}
    exec(compile(ast.Module(body=[method], type_ignores=[]), "<core validation>", "exec"), ns)
    return ns["_validate_configuration"]


class TestProbeOwnership(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "root"
        self.config = startup.build_contained_startup_config(self.root)
        self.data = self.root / "data"
        self.validator = Validator(data_dir=str(self.data))
        self.permission = self.data / ".permission_test"
        self.database = self.data / "test.db"

    def run_core(self):
        owner = SimpleNamespace(config=self.config)
        # Avoid imports of optional dependencies and credential checks.
        with patch.object(Validator, "_check_dependencies", return_value=[]), \
             patch.object(Validator, "_check_api_keys", return_value=[]):
            core_validation()(owner)
        return owner.config_validation_results

    def assert_clean(self, expected=()):
        self.assertEqual({p.name for p in self.data.iterdir()}, {"backups", "vault", *expected})

    def test_fresh_and_repeat_core_validation(self):
        for _ in range(2):
            self.assertTrue(self.run_core()["valid"])
            self.assert_clean()

    def test_regular_preexisting_probes_and_reopen(self):
        self.permission.write_bytes(b"retain permission fixture")
        with sqlite3.connect(self.database) as conn:
            conn.execute("CREATE TABLE fixture (value TEXT)")
            conn.execute("INSERT INTO fixture VALUES ('keep')")
        conn.close()
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (self.permission, self.database)}
        for _ in range(2):
            self.config = startup.build_contained_startup_config(self.root)
            self.assertTrue(self.run_core()["valid"])
            self.assert_clean((".permission_test", "test.db"))
            for p, (contents, mtime) in before.items():
                self.assertEqual(p.read_bytes(), contents)
                self.assertEqual(p.stat().st_mtime_ns, mtime)

    def test_redirected_preexisting_probes(self):
        sibling = Path(self.temp.name) / "sibling"
        sibling.mkdir()
        target = sibling / "permission"
        target.write_bytes(b"keep")
        db = sibling / "database"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE fixture (value TEXT)")
        conn.close()
        try:
            self.permission.symlink_to(target)
            self.database.symlink_to(db)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        before = (target.read_bytes(), db.read_bytes())
        self.assertTrue(self.run_core()["valid"])
        self.assertTrue(self.permission.is_symlink())
        self.assertTrue(self.database.is_symlink())
        self.assertEqual((target.read_bytes(), db.read_bytes()), before)
        self.assert_clean((".permission_test", "test.db"))

    def test_wrong_type_legacy_names(self):
        self.permission.mkdir()
        self.database.mkdir()
        (self.permission / "sentinel").write_bytes(b"keep")
        (self.database / "sentinel").write_bytes(b"keep")
        self.assertTrue(self.run_core()["valid"])
        self.assertEqual((self.permission / "sentinel").read_bytes(), b"keep")
        self.assertEqual((self.database / "sentinel").read_bytes(), b"keep")
        self.assert_clean((".permission_test", "test.db"))

    def test_missing_data_dir_is_created_and_tested(self):
        other = self.root / "new-data"
        validator = Validator(data_dir=str(other))
        self.assertEqual(validator._check_permissions(), [])
        self.assertEqual(list(other.iterdir()), [])
        self.assertEqual(validator._check_database(), [])
        self.assertEqual(list(other.iterdir()), [])

    def test_permission_failure_and_interrupt_cleanup(self):
        for failure in (OSError("synthetic write failed"), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):
                with patch("os.write", side_effect=failure):
                    if isinstance(failure, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            self.validator._check_permissions()
                    else:
                        result = self.validator._check_permissions()
                        self.assertEqual([i.component for i in result], ["permissions"])
                self.assertEqual(list(self.data.iterdir()), [])

    def test_db_failure_and_interrupt_cleanup(self):
        for failure in (sqlite3.OperationalError("synthetic open failed"), KeyboardInterrupt()):
            with self.subTest(failure=type(failure).__name__):
                with patch("sqlite3.connect", side_effect=failure):
                    if isinstance(failure, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            self.validator._check_database()
                    else:
                        result = self.validator._check_database()
                        self.assertEqual([i.component for i in result], ["database"])
                self.assertEqual(list(self.data.iterdir()), [])

    def test_db_read_failure_closes_connection_and_removes_probe(self):
        connection = Mock()
        connection.execute.side_effect = sqlite3.OperationalError("synthetic read failure")
        with patch("sqlite3.connect", return_value=connection):
            result = self.validator._check_database()
        self.assertEqual([i.component for i in result], ["database"])
        connection.close.assert_called_once_with()
        self.assertEqual(list(self.data.iterdir()), [])

    def test_interrupt_is_not_swallowed_if_cleanup_also_fails(self):
        with patch("os.write", side_effect=KeyboardInterrupt()), \
             patch.object(Path, "unlink", side_effect=PermissionError("synthetic cleanup failure")):
            with self.assertRaises(KeyboardInterrupt):
                self.validator._check_permissions()
        self.assertEqual(len(list(self.data.iterdir())), 1)

    def test_exclusive_creation_collision_and_no_cleanup_of_unowned_name(self):
        # Simulate collisions in tempfile's exclusive create, followed by a
        # fresh name. Each actual probe must preserve the existing candidate.
        import tempfile as tempmod
        for prefix, suffix, probe in (
            (".elysia-permission-", ".tmp", self.validator._check_permissions),
            (".elysia-sqlite-", ".db", self.validator._check_database),
        ):
            with self.subTest(prefix=prefix):
                collision = self.data / (prefix + "collision" + suffix)
                collision.write_bytes(b"keep")
                names = iter(("collision", "fresh"))
                with patch.object(tempmod, "_get_candidate_names", return_value=names):
                    self.assertEqual(probe(), [])
                self.assertEqual(list(names), [])
                self.assertEqual(collision.read_bytes(), b"keep")
                self.assertEqual(list(self.data.iterdir()), [collision])
                collision.unlink()

    def test_dangling_and_hardlinked_legacy_names(self):
        target = Path(self.temp.name) / "absent"
        try:
            self.permission.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        existing = Path(self.temp.name) / "existing"
        existing.write_bytes(b"keep")
        try:
            os.link(existing, self.database)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"hardlink unavailable: {exc}")
        self.assertTrue(self.run_core()["valid"])
        self.assertTrue(self.permission.is_symlink())
        self.assertFalse(target.exists())
        self.assertTrue(os.path.samefile(existing, self.database))
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assert_clean((".permission_test", "test.db"))

    def test_short_write_is_reported_and_removed(self):
        with patch("os.write", return_value=1):
            result = self.validator._check_permissions()
        self.assertEqual([i.component for i in result], ["permissions"])
        self.assertEqual(list(self.data.iterdir()), [])

    def test_reservation_failure_does_not_remove_existing_paths(self):
        self.permission.write_bytes(b"keep")
        self.database.write_bytes(b"keep")
        with patch("tempfile.mkstemp", side_effect=PermissionError("synthetic reserve failure")):
            self.assertEqual([i.component for i in self.validator._check_permissions()],
                             ["permissions"])
            self.assertEqual([i.component for i in self.validator._check_database()],
                             ["database"])
        self.assertEqual(self.permission.read_bytes(), b"keep")
        self.assertEqual(self.database.read_bytes(), b"keep")

    def test_replaced_db_probe_preserved_and_failure_reported(self):
        held = self.data / "held"
        replacement = b"replacement"
        def replace_during_connect(path, *args, **kwargs):
            p = Path(url2pathname(urlsplit(path).path)) if kwargs.get("uri") else Path(path)
            p.rename(held)
            p.write_bytes(replacement)
            raise sqlite3.OperationalError("synthetic replacement")
        with patch("sqlite3.connect", side_effect=replace_during_connect):
            result = self.validator._check_database()
        self.assertEqual([i.component for i in result], ["database"])
        survivors = [p for p in self.data.iterdir() if p != held]
        self.assertEqual(len(survivors), 1)
        self.assertEqual(survivors[0].read_bytes(), replacement)

    def test_cleanup_failure_is_not_reported_as_success(self):
        with patch.object(Path, "unlink", side_effect=PermissionError("synthetic cleanup failure")):
            result = self.validator._check_permissions()
        self.assertEqual([i.component for i in result], ["permissions"])
        self.assertEqual(len(list(self.data.iterdir())), 1)

    def test_directory_setup_failure_preserves_structured_errors(self):
        other = self.root / "bad-data"
        other.write_bytes(b"keep")
        validator = Validator(data_dir=str(other))
        with patch.object(Validator, "_check_dependencies", return_value=[]), \
             patch.object(Validator, "_check_api_keys", return_value=[]):
            result = validator.validate_all()
        self.assertFalse(result["valid"])
        self.assertEqual({i["component"] for i in result["errors"]},
                         {"directories", "permissions", "database"})
        self.assertEqual(other.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
