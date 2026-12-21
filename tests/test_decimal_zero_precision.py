import contextlib
import hashlib
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path


_MODULE_NAME = "structured_field_decimal_zero_test"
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
    previous_package = sys.modules.get(package_name)
    previous_child = sys.modules.get(child_name)
    created_package = previous_package is None
    package = previous_package or types.ModuleType(package_name)
    if created_package:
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
        if previous_child is None:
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
        if created_package:
            sys.modules.pop(package_name, None)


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


if __name__ == "__main__":
    unittest.main()
