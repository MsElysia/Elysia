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

    def test_rc_portable_manifest_admission(self):
        self.populate("rc-slice")
        runner = self.root / "scripts/run_windows_intel_rc_tests.py"
        for name in ("tests/a.py", "tests/sub/b.py", "tests/test space.py"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic", encoding="utf-8")
        # Synthetic dependency-discovery evidence only; never import packages.
        def available(name, module):
            return {"module": module, "version": "synthetic", "status": "DISCOVERABLE"}

        valid = ["tests/a.py", "tests/sub/b.py", "tests/test space.py"]
        invalid_paths = [
            "tests/../outside.py", r"tests/..\outside.py", r"tests/sub\b.py",
            "tests//a.py", "tests/./a.py", "tests/", "tests/a.py/",
            "/tests/a.py", "C:/tests/a.py", "tests/C:/a.py",
            "tests/a.py:stream", "tests/CON.py", "tests/sub/NUL/test.py",
            "tests/a.py.", "tests/sub /b.py", "tests/bad?.py",
            "tests/bad\x00.py", "tests/bad\n.py",
        ]
        invalid = [repr([path]) for path in invalid_paths] + [
            repr(["tests/a.py", "tests/a.py"]),
            repr(["tests/a.py", "tests/A.py"]),
            "[]", "('tests/a.py',)", "[1]", "compute_list()",
        ]
        cases = {"valid": "RC_REQUIRED = " + repr(valid)}
        cases.update({f"invalid {value!r}": "RC_REQUIRED = " + value for value in invalid})
        cases.update({
            "multiple": "RC_REQUIRED = ['tests/a.py']\nRC_REQUIRED = ['tests/missing.py']",
            "first invalid": "RC_REQUIRED = []\nRC_REQUIRED = ['tests/a.py']",
            "annotated second": "RC_REQUIRED = ['tests/a.py']\nRC_REQUIRED: list = []",
            "augmented second": "RC_REQUIRED = ['tests/a.py']\nRC_REQUIRED += ['tests/missing.py']",
            "conditional second": "RC_REQUIRED = ['tests/a.py']\nif flag: RC_REQUIRED = []",
            "chained": "RC_REQUIRED = OTHER = ['tests/a.py']",
            "invalid syntax": "RC_REQUIRED = [",
        })
        with patch.object(checker, "dependency_state", side_effect=available):
            for label, source in cases.items():
                with self.subTest(label=label):
                    runner.write_text(source + "\nraise RuntimeError('do not execute')", encoding="utf-8")
                    output = io.StringIO()
                    with redirect_stdout(output):
                        code = checker.main(["--root", str(self.root), "--profile", "rc-slice"])
                    report = json.loads(output.getvalue())
                    profile = report["profiles"]["rc-slice"]
                    self.assertEqual(checker.rc_required_files(self.root),
                                     tuple(valid) if label == "valid" else None)
                    self.assertEqual(code, 0 if label == "valid" else 2)
                    self.assertEqual(profile["rc_test_list_unreadable"], label != "valid")
                    self.assertEqual(profile["missing_source_files"], [])
                    self.assertEqual(profile["status"], "PREREQUISITES_DISCOVERABLE"
                                     if label == "valid" else "BLOCKED")
                    self.assertEqual(report["acceptance"], "NOT_RUN")
                    self.assertFalse(report["tests_executed"])
                    self.assertNotIn(str(self.root), output.getvalue())

    def test_rc_manifest_rejects_direct_mutations_and_named_bindings(self):
        self.populate("rc-slice")
        runner = self.root / "scripts/run_windows_intel_rc_tests.py"
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests/a.py").write_text("synthetic", encoding="utf-8")
        original = "RC_REQUIRED = ['tests/a.py']\n"
        cases = {
            "index": "RC_REQUIRED[0] = 'tests/missing.py'",
            "slice": "RC_REQUIRED[:] = ['tests/missing.py']",
            "slice delete": "del RC_REQUIRED[:]",
            "import alias": "import sys as RC_REQUIRED",
            "function binding": "def RC_REQUIRED(): return []",
            "match capture": "match ['tests/missing.py']:\n    case RC_REQUIRED: pass",
            "index augmented": "RC_REQUIRED[0] += '.missing'",
            "tuple target": "RC_REQUIRED[0], other = ('tests/missing.py', 1)",
            "item delete": "del RC_REQUIRED[0]",
            "append": "RC_REQUIRED.append('tests/missing.py')",
            "extend": "RC_REQUIRED.extend(['tests/missing.py'])",
            "clear": "RC_REQUIRED.clear()",
            "dunder mutation": "RC_REQUIRED.__setitem__(0, 'tests/missing.py')",
            "from import alias": "from sys import argv as RC_REQUIRED",
            "direct import": "import RC_REQUIRED",
            "async function": "async def RC_REQUIRED(): return []",
            "class binding": "class RC_REQUIRED: pass",
            "exception binding": "try: pass\nexcept Exception as RC_REQUIRED: pass",
            "star capture": "match []:\n    case [*RC_REQUIRED]: pass",
            "mapping capture": "match {}:\n    case {**RC_REQUIRED}: pass",
            "argument binding": "def helper(RC_REQUIRED): pass",
        }
        safe_reads = "def main(): return [*RC_REQUIRED]\nlength = len(RC_REQUIRED)\nfirst = RC_REQUIRED[0]\ncopy = RC_REQUIRED.copy()"
        def available(name, module):
            return {"module": module, "version": "synthetic", "status": "DISCOVERABLE"}

        with patch.object(checker, "dependency_state", side_effect=available):
            for label, suffix in {**cases, "read only": safe_reads}.items():
                with self.subTest(label=label):
                    runner.write_text(original + suffix + "\nraise RuntimeError('do not execute')",
                                      encoding="utf-8")
                    output = io.StringIO()
                    with redirect_stdout(output):
                        code = checker.main(["--root", str(self.root), "--profile", "rc-slice"])
                    report = json.loads(output.getvalue())
                    profile = report["profiles"]["rc-slice"]
                    admitted = label == "read only"
                    self.assertEqual(checker.rc_required_files(self.root),
                                     ("tests/a.py",) if admitted else None)
                    self.assertEqual(code, 0 if admitted else 2)
                    self.assertEqual(profile["rc_test_list_unreadable"], not admitted)
                    self.assertEqual(profile["missing_source_files"], [])
                    self.assertEqual(profile["status"],
                                     "PREREQUISITES_DISCOVERABLE" if admitted else "BLOCKED")
                    self.assertEqual(report["acceptance"], "NOT_RUN")
                    self.assertFalse(report["tests_executed"])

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

    def test_document_focused_inventory_matches_direct_fixture_contract(self):
        packages, files = checker.PROFILES["document-focused"]
        self.assertEqual(set(packages), {"pytest", "Flask", "Werkzeug", "Flask-SocketIO", "requests"})
        self.assertEqual(len(packages), len(set(packages)))
        self.assertEqual(checker.DEPENDENCIES["Werkzeug"], "werkzeug")
        expected = {
            "pytest.ini", "tests/conftest.py", "requirements.txt", "requirements-documents.txt",
            "tests/test_document_exact_chunk_preview.py", "tests/test_document_ai_suggestion.py",
            "tests/test_document_exact_chunk_preview_ui.js", "tests/test_document_save_queue.js",
            "tests/test_control_panel_restricted_runtime.py", "tests/test_conversation_store_containment.py",
            "tests/test_ea11a_local_chat_circuit.py", "project_guardian/__init__.py",
            "project_guardian/ui_control_panel.py", "project_guardian/document_ingestion.py",
            "project_guardian/memory.py", "project_guardian/memory_paths.py",
            "project_guardian/contained_startup.py", "project_guardian/local_memory_chat.py",
            "project_guardian/approved_fact_recall.py", "project_guardian/restricted_runtime_adapter.py",
        }
        self.assertEqual(set(files), expected)
        self.assertEqual(len(files), len(expected))

    def test_document_focused_every_missing_file_and_package_blocks(self):
        self.populate("document-focused")
        packages, files = checker.PROFILES["document-focused"]
        def available(name, module):
            return {"module": module, "version": "synthetic", "status": "DISCOVERABLE"}

        with patch.object(checker.shutil, "which", return_value=str(self.root / "private-node")), \
             patch.object(checker, "dependency_state", side_effect=available):
            for missing in files:
                with self.subTest(missing_file=missing):
                    path = self.root / missing
                    path.unlink()
                    result = checker.inspect(self.root, ("document-focused",))
                    self.assertEqual(result["profiles"]["document-focused"]["missing_source_files"], [missing])
                    self.assertEqual(result["profiles"]["document-focused"]["status"], "BLOCKED")
                    self.assertEqual(result["acceptance"], "NOT_RUN")
                    self.assertFalse(result["tests_executed"])
                    path.write_text("synthetic", encoding="utf-8")
        with patch.object(checker.shutil, "which", return_value="synthetic-node"):
            for missing in packages:
                for state in ("MISSING", "INCOMPLETE"):
                    with self.subTest(missing_package=missing, state=state):
                        def probe(name, module):
                            return {"module": module, "version": None if name == missing else "synthetic",
                                    "status": state if name == missing else "DISCOVERABLE"}
                        with patch.object(checker, "dependency_state", side_effect=probe):
                            result = checker.inspect(self.root, ("document-focused",))
                        profile = result["profiles"]["document-focused"]
                        self.assertEqual(profile["unavailable_dependencies"], [missing])
                        self.assertEqual(profile["missing_source_files"], [])
                        self.assertEqual(profile["status"], "BLOCKED")

    def test_document_focused_cli_node_and_profile_isolation(self):
        self.populate("document-focused")
        self.populate("startup-stdlib")
        def available(name, module):
            return {"module": module, "version": "synthetic", "status": "DISCOVERABLE"}
        with patch.object(checker, "dependency_state", side_effect=available):
            for node, error, expected in (
                (None, None, 2), (None, OSError("private path"), 2),
                (str(self.root / "private-node"), None, 0),
            ):
                with self.subTest(node_discoverable=expected == 0, error=bool(error)):
                    with patch.object(checker.shutil, "which", return_value=node, side_effect=error) as which:
                        output = io.StringIO()
                        with redirect_stdout(output):
                            code = checker.main(["--root", str(self.root), "--profile", "document-focused",
                                                 "--profile", "startup-stdlib"])
                        which.assert_called_once_with("node")
                    report = json.loads(output.getvalue())
                    profile = report["profiles"]["document-focused"]
                    self.assertEqual(code, expected)
                    self.assertEqual(profile["unavailable_executables"], [] if expected == 0 else ["node"])
                    self.assertEqual(profile["status"], "PREREQUISITES_DISCOVERABLE" if expected == 0 else "BLOCKED")
                    self.assertEqual(report["profiles"]["startup-stdlib"]["status"], "PREREQUISITES_DISCOVERABLE")
                    self.assertNotIn("unavailable_executables", report["profiles"]["startup-stdlib"])
                    self.assertEqual(report["acceptance"], "NOT_RUN")
                    self.assertFalse(report["tests_executed"])
                    self.assertNotIn(str(self.root), output.getvalue())
            with patch.object(checker.shutil, "which", side_effect=AssertionError("unexpected lookup")):
                self.assertEqual(checker.inspect(self.root, ("startup-stdlib",))["profiles"]
                                 ["startup-stdlib"]["status"], "PREREQUISITES_DISCOVERABLE")

    def test_document_focused_reports_combined_blockers_without_execution(self):
        self.populate("document-focused")
        (self.root / "tests/test_document_exact_chunk_preview_ui.js").unlink()
        def probe(name, module):
            return {"module": module, "version": None if name == "Werkzeug" else "synthetic",
                    "status": "MISSING" if name == "Werkzeug" else "DISCOVERABLE"}
        wheelhouse = self.root / "wheels"
        wheelhouse.mkdir()
        (wheelhouse / "Werkzeug-3.1.0-py3-none-any.whl").write_bytes(b"synthetic filename only")
        with patch.object(checker.shutil, "which", return_value=None), \
             patch.object(checker, "dependency_state", side_effect=probe):
            report = checker.inspect(self.root, ("document-focused",), wheelhouse)
        self.assertEqual(report["profiles"]["document-focused"], {
            "status": "BLOCKED", "unavailable_dependencies": ["Werkzeug"],
            "missing_source_files": ["tests/test_document_exact_chunk_preview_ui.js"],
            "rc_test_list_unreadable": False, "unavailable_executables": ["node"],
        })
        self.assertTrue(report["dependencies"]["Werkzeug"]["wheel_filename_present"])
        self.assertEqual(report["cache_resolution"], "NOT_ATTEMPTED")
        self.assertEqual(report["acceptance"], "NOT_RUN")
        self.assertFalse(report["tests_executed"])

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
