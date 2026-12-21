import contextlib
import hashlib
import importlib
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path


_MODULE_NAME = "structured_field_decimal_zero_test"
_MISSING = object()
_SOURCE = (
    Path(__file__).resolve().parents[1]
    / "project_guardian"
    / "structured_field_extraction.py"
)


def _load_source(source=_SOURCE, module_name=_MODULE_NAME):
    spec = importlib.util.spec_from_file_location(module_name, source)
    if spec is None or spec.loader is None:
        raise ImportError("unable to load structured extraction module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def _local_memory_chat_stub():
    package_name = "project_guardian"
    child_name = "project_guardian.local_memory_chat"
    previous_package = sys.modules.get(package_name, _MISSING)
    previous_child = sys.modules.get(child_name, _MISSING)
    replace_package = previous_package is _MISSING or previous_package is None
    package = types.ModuleType(package_name) if replace_package else previous_package
    if replace_package:
        package.__path__ = []
        sys.modules[package_name] = package
    had_attribute = hasattr(package, "local_memory_chat")
    previous_attribute = getattr(package, "local_memory_chat", None)
    child = types.ModuleType(child_name)
    child.canonical = lambda value: value
    sys.modules[child_name] = child
    package.local_memory_chat = child
    try:
        yield
    finally:
        if previous_child is _MISSING:
            sys.modules.pop(child_name, None)
        else:
            sys.modules[child_name] = previous_child
        if had_attribute:
            package.local_memory_chat = previous_attribute
        else:
            try:
                del package.local_memory_chat
            except AttributeError:
                pass
        if previous_package is _MISSING:
            sys.modules.pop(package_name, None)
        else:
            sys.modules[package_name] = previous_package


class DecimalZeroPrecisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_source()

    @staticmethod
    def _schema(decimal_places=None):
        field = {
            "id": "measurement",
            "type": "decimal",
            "required": True,
            "labels": ["Measurement"],
        }
        if decimal_places is not None:
            field["decimal_places"] = decimal_places
        return {"fields": [field]}

    def _extract(self, value, decimal_places=None):
        text = f"Measurement: {value}"
        return self.module.extract_fields(
            schema=self._schema(decimal_places),
            excerpts=[
                {
                    "relative_path": "measurement.md",
                    "excerpt": text,
                    "source_sha256": "a" * 64,
                    "folder_fingerprint": "folder-proof",
                }
            ],
        )["fields"]["measurement"]

    def test_zero_places_rounds_actual_scalar_and_preserves_provenance(self):
        for raw, expected in (
            ("12.6", "13"),
            ("-12.6", "-13"),
            ("12.5", "12"),
            ("13.5", "14"),
        ):
            with self.subTest(raw=raw):
                field = self._extract(raw, 0)
                self.assertEqual(field["status"], "verified")
                self.assertEqual(field["normalized_value"], expected)
                self.assertEqual(field["original_source_value"], raw)
                self.assertEqual(field["source_span"], f"Measurement: {raw}")
                self.assertEqual(field["source_document"], "measurement.md")
                self.assertEqual(field["source_sha256"], "a" * 64)
                self.assertEqual(field["folder_fingerprint"], "folder-proof")
                self.assertEqual(
                    field["excerpt_sha256"],
                    hashlib.sha256(f"Measurement: {raw}".encode()).hexdigest(),
                )
                self.assertTrue(field["validation"])

    def test_default_and_nonzero_places_are_unchanged(self):
        expected = {
            None: "1.23",
            1: "1.2",
            2: "1.23",
            3: "1.235",
            4: "1.2346",
            5: "1.23457",
            6: "1.234567",
        }
        for places, normalized in expected.items():
            with self.subTest(places=places):
                self.assertEqual(
                    self._extract("1.234567", places)["normalized_value"],
                    normalized,
                )

    def test_schema_rejects_bool_out_of_range_and_invalid_places(self):
        invalid = (False, True, -1, 7, "0", 0.0, None)
        for places in invalid:
            with self.subTest(places=places):
                schema = self._schema(0)
                schema["fields"][0]["decimal_places"] = places
                with self.assertRaisesRegex(
                    self.module.ExtractionError,
                    "decimal_places invalid",
                ):
                    self.module.validate_extraction_schema(schema)

    def test_zero_places_flow_through_table_and_labeled_record_paths(self):
        schema = {
            "schema_id": "measurement_record",
            "record_key_field": "name",
            "fields": [
                {
                    "id": "name",
                    "type": "string",
                    "required": True,
                    "labels": ["Name"],
                    "max_length": 40,
                },
                {
                    "id": "measurement",
                    "type": "decimal",
                    "required": True,
                    "labels": ["Measurement"],
                    "decimal_places": 0,
                },
            ],
        }
        table = self.module.extract_records(
            schema=schema,
            excerpts=[
                {
                    "relative_path": "table.md",
                    "excerpt": (
                        "| Name | Measurement |\n"
                        "| --- | --- |\n"
                        "| Positive | 12.6 |\n"
                        "| Negative | -12.6 |"
                    ),
                    "source_sha256": "b" * 64,
                }
            ],
            structures=["markdown_table"],
        )
        self.assertEqual(
            [r["fields"]["measurement"]["normalized_value"] for r in table["records"]],
            ["13", "-13"],
        )
        self.assertTrue(all(r["status"] == "verified" for r in table["records"]))
        self.assertTrue(
            all(r["source_sha256"] == "b" * 64 for r in table["records"])
        )

        labeled = self.module.extract_records(
            schema=schema,
            excerpts=[
                {
                    "relative_path": "blocks.md",
                    "excerpt": "Name: Sample\nMeasurement: 12.6",
                    "source_sha256": "c" * 64,
                }
            ],
            structures=["labeled_block"],
        )
        self.assertEqual(labeled["verified_record_count"], 1)
        self.assertEqual(
            labeled["records"][0]["fields"]["measurement"]["normalized_value"],
            "13",
        )
        self.assertEqual(labeled["records"][0]["source_sha256"], "c" * 64)

    def test_conflict_and_model_candidate_keep_verification_rules(self):
        conflict = self.module.extract_fields(
            schema=self._schema(0),
            excerpts=[
                {"relative_path": "a.md", "excerpt": "Measurement: 12.6"},
                {"relative_path": "b.md", "excerpt": "Measurement: 13.6"},
            ],
            require_verified_required=False,
        )
        self.assertEqual(conflict["fields"]["measurement"]["status"], "conflicting")
        self.assertFalse(conflict["fields"]["measurement"]["validation"])

        class Model:
            def generate(self, messages, *, json_mode=False):
                return (
                    '{"fields":{"measurement":{"value":"12.6",'
                    '"source_span":"Reading: 12.6",'
                    '"relative_path":"reading.md"}}}'
                )

        before_package = sys.modules.get("project_guardian")
        before_child = sys.modules.get("project_guardian.local_memory_chat")
        with _local_memory_chat_stub():
            model_out = self.module.extract_fields(
                schema=self._schema(0),
                excerpts=[
                    {"relative_path": "reading.md", "excerpt": "Reading: 12.6"}
                ],
                model=Model(),
            )
        self.assertIs(sys.modules.get("project_guardian"), before_package)
        self.assertIs(
            sys.modules.get("project_guardian.local_memory_chat"),
            before_child,
        )
        field = model_out["fields"]["measurement"]
        self.assertEqual(field["normalized_value"], "13")
        self.assertEqual(field["status"], "verified")
        self.assertEqual(field["extraction_method"], "model_candidate_host_verified")

    def test_isolated_loader_does_not_register_on_success_or_failure(self):
        before = sys.modules.get(_MODULE_NAME)
        _load_source()
        self.assertIs(sys.modules.get(_MODULE_NAME), before)

        with tempfile.TemporaryDirectory() as directory:
            invalid = Path(directory) / "invalid.py"
            invalid.write_text("def broken(:\n", encoding="utf-8")
            failure_name = _MODULE_NAME + "_failure"
            failure_before = sys.modules.get(failure_name)
            with self.assertRaises(SyntaxError):
                _load_source(invalid, failure_name)
            self.assertIs(sys.modules.get(failure_name), failure_before)

    def test_stub_restores_all_registry_and_parent_attribute_states(self):
        package_name = "project_guardian"
        child_name = "project_guardian.local_memory_chat"
        outer_package = sys.modules.get(package_name, _MISSING)
        outer_child = sys.modules.get(child_name, _MISSING)

        def install_registry(name, state, module_name):
            if state == "absent":
                sys.modules.pop(name, None)
                return _MISSING
            if state == "none":
                sys.modules[name] = None
                return None
            module = types.ModuleType(module_name)
            sys.modules[name] = module
            return module

        cases = []
        for parent_state in ("absent", "none"):
            for child_state in ("absent", "none", "module"):
                for raises in (False, True):
                    cases.append((parent_state, child_state, "unavailable", raises))
        for child_state in ("absent", "none", "module"):
            for attribute_state in ("absent", "none", "object"):
                for raises in (False, True):
                    cases.append(("module", child_state, attribute_state, raises))

        try:
            for parent_state, child_state, attribute_state, raises in cases:
                with self.subTest(
                    parent=parent_state,
                    child=child_state,
                    attribute=attribute_state,
                    raises=raises,
                ):
                    parent = install_registry(
                        package_name,
                        parent_state,
                        package_name,
                    )
                    if isinstance(parent, types.ModuleType):
                        parent.__path__ = []
                        if attribute_state == "none":
                            parent.local_memory_chat = None
                        elif attribute_state == "object":
                            parent.local_memory_chat = object()
                    child = install_registry(child_name, child_state, child_name)
                    parent_present = package_name in sys.modules
                    child_present = child_name in sys.modules
                    attribute_present = (
                        isinstance(parent, types.ModuleType)
                        and hasattr(parent, "local_memory_chat")
                    )
                    attribute = (
                        parent.local_memory_chat if attribute_present else _MISSING
                    )

                    try:
                        with _local_memory_chat_stub():
                            self.assertIsInstance(
                                sys.modules[package_name],
                                types.ModuleType,
                            )
                            self.assertIsInstance(
                                sys.modules[child_name],
                                types.ModuleType,
                            )
                            if raises:
                                raise RuntimeError("synthetic body failure")
                    except RuntimeError:
                        if not raises:
                            raise

                    self.assertEqual(package_name in sys.modules, parent_present)
                    if parent_present:
                        self.assertIs(sys.modules[package_name], parent)
                    self.assertEqual(child_name in sys.modules, child_present)
                    if child_present:
                        self.assertIs(sys.modules[child_name], child)
                    if isinstance(parent, types.ModuleType):
                        self.assertEqual(
                            hasattr(parent, "local_memory_chat"),
                            attribute_present,
                        )
                        if attribute_present:
                            self.assertIs(parent.local_memory_chat, attribute)
        finally:
            if outer_package is _MISSING:
                sys.modules.pop(package_name, None)
            else:
                sys.modules[package_name] = outer_package
            if outer_child is _MISSING:
                sys.modules.pop(child_name, None)
            else:
                sys.modules[child_name] = outer_child

        self.assertEqual(len(cases), 30)

    def test_stub_nesting_and_none_import_block_survive(self):
        package_name = "project_guardian"
        child_name = "project_guardian.local_memory_chat"
        outer_package = sys.modules.get(package_name, _MISSING)
        outer_child = sys.modules.get(child_name, _MISSING)
        try:
            package = types.ModuleType(package_name)
            package.__path__ = []
            initial_attribute = object()
            initial_child = types.ModuleType(child_name)
            package.local_memory_chat = initial_attribute
            sys.modules[package_name] = package
            sys.modules[child_name] = initial_child

            with _local_memory_chat_stub():
                outer_stub = sys.modules[child_name]
                self.assertIs(package.local_memory_chat, outer_stub)
                with _local_memory_chat_stub():
                    self.assertIsNot(sys.modules[child_name], outer_stub)
                self.assertIs(sys.modules[child_name], outer_stub)
                self.assertIs(package.local_memory_chat, outer_stub)
            self.assertIs(sys.modules[child_name], initial_child)
            self.assertIs(package.local_memory_chat, initial_attribute)

            package.local_memory_chat = None
            sys.modules[child_name] = None
            with _local_memory_chat_stub():
                pass
            self.assertIn(child_name, sys.modules)
            self.assertIsNone(sys.modules[child_name])
            self.assertIsNone(package.local_memory_chat)
            with self.assertRaises(ModuleNotFoundError):
                importlib.import_module(child_name)
        finally:
            if outer_package is _MISSING:
                sys.modules.pop(package_name, None)
            else:
                sys.modules[package_name] = outer_package
            if outer_child is _MISSING:
                sys.modules.pop(child_name, None)
            else:
                sys.modules[child_name] = outer_child


if __name__ == "__main__":
    unittest.main()
