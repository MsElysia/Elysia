"""Synthetic preflight states; no real dependency installation or app imports."""
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "offline_readiness", Path(__file__).resolve().parents[1] / "scripts/check_offline_test_readiness.py")
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


class OfflineReadinessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def populate(self, profile):
        for name in checker.PROFILES[profile][1]:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic", encoding="utf-8")

    def test_discovery_requires_module_and_metadata(self):
        with patch.object(checker.importlib.util, "find_spec", return_value=object()), \
             patch.object(checker.metadata, "version", return_value="7.4.0"):
            self.assertEqual(checker.dependency_state("pytest", "pytest")["status"], "DISCOVERABLE")
        with patch.object(checker.importlib.util, "find_spec", return_value=None), \
             patch.object(checker.metadata, "version", return_value="7.4.0"):
            self.assertEqual(checker.dependency_state("pytest", "pytest")["status"], "INCOMPLETE")
        with patch.object(checker.importlib.util, "find_spec", return_value=object()), \
             patch.object(checker.metadata, "version", side_effect=checker.metadata.PackageNotFoundError):
            self.assertEqual(checker.dependency_state("pytest", "pytest")["status"], "INCOMPLETE")
        with patch.object(checker.importlib.util, "find_spec", return_value=None), \
             patch.object(checker.metadata, "version", side_effect=checker.metadata.PackageNotFoundError):
            self.assertEqual(checker.dependency_state("pytest", "pytest")["status"], "MISSING")

    def test_subset_available_does_not_certify_other_subset(self):
        self.populate("startup-stdlib")
        self.populate("receipt-pytest")
        with patch.object(checker, "dependency_state", return_value={
            "status": "MISSING", "version": None, "module": "pytest"
        }):
            report = checker.inspect(self.root, ("startup-stdlib", "receipt-pytest"))
        self.assertEqual(report["profiles"]["startup-stdlib"]["status"], "PREREQUISITES_DISCOVERABLE")
        self.assertEqual(report["profiles"]["receipt-pytest"]["unavailable_dependencies"], ["pytest"])
        self.assertEqual(report["profiles"]["receipt-pytest"]["status"], "BLOCKED")
        self.assertFalse(report["tests_executed"])
        self.assertEqual(report["acceptance"], "NOT_RUN")

    def test_wheel_filename_is_not_installed_dependency_or_resolved_cache(self):
        self.populate("receipt-pytest")
        wheelhouse = self.root / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "pytest-7.4.0-py3-none-any.whl").write_bytes(b"not a wheel")
        with patch.object(checker, "dependency_state", return_value={
            "status": "MISSING", "version": None, "module": "pytest"
        }):
            report = checker.inspect(self.root, ("receipt-pytest",), wheelhouse)
        self.assertTrue(report["dependencies"]["pytest"]["wheel_filename_present"])
        self.assertEqual(report["profiles"]["receipt-pytest"]["status"], "BLOCKED")
        self.assertEqual(report["cache_resolution"], "NOT_ATTEMPTED")

    def test_missing_wheelhouse_is_distinct_from_empty(self):
        self.assertEqual(checker.wheelhouse_state(None), ("NOT_INSPECTED", set()))
        self.assertEqual(checker.wheelhouse_state(self.root / "absent"), ("UNAVAILABLE", set()))
        self.assertEqual(checker.wheelhouse_state(self.root), ("INSPECTED_FILENAMES_ONLY", set()))

    def test_cache_directory_presence_is_not_resolution(self):
        self.assertEqual(checker.cache_directory_state(None), "NOT_INSPECTED")
        self.assertEqual(checker.cache_directory_state(self.root / "absent"), "MISSING")
        self.assertEqual(checker.cache_directory_state(self.root), "EMPTY")
        (self.root / "opaque-cache-entry").write_bytes(b"synthetic")
        self.assertEqual(checker.cache_directory_state(self.root), "PRESENT_NOT_RESOLVED")
        self.assertEqual(checker.cache_directory_state(self.root / "opaque-cache-entry"), "UNAVAILABLE")

    def test_existing_rc_list_drives_missing_source_checks(self):
        self.populate("rc-slice")
        runner = self.root / "scripts/run_windows_intel_rc_tests.py"
        runner.write_text('RC_REQUIRED = ["tests/test_extra.py"]\nraise RuntimeError("do not execute")')
        def available(name, module):
            return {"module": module, "version": "1.0", "status": "DISCOVERABLE"}
        with patch.object(checker, "dependency_state", side_effect=available):
            before = checker.inspect(self.root, ("rc-slice",))
            self.assertIn("tests/test_extra.py", before["profiles"]["rc-slice"]["missing_source_files"])
            (self.root / "tests").mkdir(exist_ok=True)
            (self.root / "tests/test_extra.py").write_text("synthetic")
            after = checker.inspect(self.root, ("rc-slice",))
        self.assertEqual(before["profiles"]["rc-slice"]["status"], "BLOCKED")
        self.assertEqual(after["profiles"]["rc-slice"]["status"], "PREREQUISITES_DISCOVERABLE")
        self.assertEqual(after["acceptance"], "NOT_RUN")

    def test_dynamic_or_invalid_rc_manifest_does_not_execute_or_pass(self):
        self.populate("rc-slice")
        runner = self.root / "scripts/run_windows_intel_rc_tests.py"
        runner.write_text('RC_REQUIRED = compute_list()')
        with patch.object(checker, "dependency_state", side_effect=lambda name, mod: {
            "module": mod, "version": "1", "status": "DISCOVERABLE"
        }):
            report = checker.inspect(self.root, ("rc-slice",))
        self.assertTrue(report["profiles"]["rc-slice"]["rc_test_list_unreadable"])
        self.assertEqual(report["profiles"]["rc-slice"]["status"], "BLOCKED")

    def test_cli_exit_status_and_no_private_path_output(self):
        output = io.StringIO()
        with redirect_stdout(output):
            status = checker.main(["--root", str(self.root), "--profile", "startup-stdlib"])
        self.assertEqual(status, 2)
        self.assertNotIn(str(self.root), output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["acceptance"], "NOT_RUN")
        self.populate("startup-stdlib")
        output = io.StringIO()
        with redirect_stdout(output):
            status = checker.main(["--root", str(self.root), "--profile", "startup-stdlib"])
        self.assertEqual(status, 0)
        self.assertFalse(json.loads(output.getvalue())["tests_executed"])

    def test_approval_dependencies_and_source_are_independently_checked(self):
        self.populate("review-pytest")
        (self.root / "tests/test_review_decision_endpoints.py").unlink()
        def probe(name, mod):
            return {"module": mod, "version": None if name == "python-multipart" else "1",
                    "status": "MISSING" if name == "python-multipart" else "DISCOVERABLE"}
        with patch.object(checker, "dependency_state", side_effect=probe):
            report = checker.inspect(self.root, ("review-pytest",))
        profile = report["profiles"]["review-pytest"]
        self.assertEqual(profile["unavailable_dependencies"], ["python-multipart"])
        self.assertEqual(profile["missing_source_files"], ["tests/test_review_decision_endpoints.py"])
        self.assertEqual(profile["status"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()
