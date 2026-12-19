from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from zipfile import ZipFile

from docx import Document
from lxml import etree

from project_guardian import document_ingestion as ingestion
from project_guardian.memory import MemoryCore


class DocxBlockOrderTests(unittest.TestCase):
    WORD_NAMESPACE = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    MARKUP_COMPATIBILITY_NAMESPACE = (
        "http://schemas.openxmlformats.org/markup-compatibility/2006"
    )
    FOREIGN_NAMESPACE = "urn:elysia:synthetic-extension"

    def save_document(self, build) -> Path:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "ordered.docx"
        document = Document()
        build(document)
        document.save(path)
        return path

    @staticmethod
    def add_table(document, rows):
        table = document.add_table(rows=len(rows), cols=len(rows[0]))
        for row, values in zip(table.rows, rows):
            for cell, value in zip(row.cells, values):
                cell.text = value

    def save_document_with_foreign_block(self, local_name, text=None) -> Path:
        path = self.save_document(
            lambda document: (
                document.add_paragraph("alpha"),
                document.add_paragraph("omega"),
            )
        )
        with ZipFile(path) as archive:
            members = [(entry, archive.read(entry.filename)) for entry in archive.infolist()]

        rewritten = []
        for entry, content in members:
            if entry.filename == "word/document.xml":
                root = etree.fromstring(content)
                replacement = etree.Element(
                    root.tag,
                    nsmap={**root.nsmap, "ex": self.FOREIGN_NAMESPACE},
                )
                replacement.attrib.update(root.attrib)
                replacement.text = root.text
                replacement.tail = root.tail
                for child in list(root):
                    replacement.append(child)
                root = replacement
                ignorable_name = (
                    f"{{{self.MARKUP_COMPATIBILITY_NAMESPACE}}}Ignorable"
                )
                ignorable = root.get(ignorable_name, "").split()
                root.set(ignorable_name, " ".join([*ignorable, "ex"]))
                body = root.find(f"{{{self.WORD_NAMESPACE}}}body")
                foreign = etree.Element(f"{{{self.FOREIGN_NAMESPACE}}}{local_name}")
                foreign.text = text
                body.insert(1, foreign)
                content = etree.tostring(
                    root,
                    encoding="UTF-8",
                    xml_declaration=True,
                    standalone=True,
                )
            rewritten.append((entry, content))

        with ZipFile(path, "w") as archive:
            for entry, content in rewritten:
                archive.writestr(entry, content)
        return path

    def assert_foreign_block_is_ignored(self, local_name, text=None) -> None:
        path = self.save_document_with_foreign_block(local_name, text)
        parsed = Document(path)
        self.assertEqual([paragraph.text for paragraph in parsed.paragraphs], ["alpha", "omega"])
        self.assertEqual(parsed.tables, [])
        expected = "alpha\nomega"
        self.assertEqual(ingestion.extract(path, ".docx"), [expected])
        result = ingestion.extract_chunks(path, ".docx", "doc_foreign")
        self.assertEqual(result["chunks"][0][0], expected)

    def test_foreign_namespace_paragraph_is_ignored_in_both_paths(self) -> None:
        self.assert_foreign_block_is_ignored("p", "FOREIGN_NOT_WORD_TEXT")

    def test_foreign_namespace_table_is_ignored_in_both_paths(self) -> None:
        self.assert_foreign_block_is_ignored("tbl")

    def test_paragraph_table_paragraph_order_in_both_paths(self) -> None:
        def build(document):
            document.add_paragraph("INTRO_MARK")
            self.add_table(
                document,
                [
                    ("TABLE_ONE_ROW_ONE_A", "TABLE_ONE_ROW_ONE_B"),
                    ("TABLE_ONE_ROW_TWO_A", "TABLE_ONE_ROW_TWO_B"),
                ],
            )
            document.add_paragraph("MIDDLE_MARK")
            self.add_table(
                document,
                [("TABLE_TWO_ROW_ONE_A", "TABLE_TWO_ROW_ONE_B")],
            )
            document.add_paragraph("FINAL_MARK")

        path = self.save_document(build)
        expected = "\n".join(
            [
                "INTRO_MARK",
                "TABLE_ONE_ROW_ONE_A | TABLE_ONE_ROW_ONE_B",
                "TABLE_ONE_ROW_TWO_A | TABLE_ONE_ROW_TWO_B",
                "MIDDLE_MARK",
                "TABLE_TWO_ROW_ONE_A | TABLE_TWO_ROW_ONE_B",
                "FINAL_MARK",
            ]
        )

        self.assertEqual(ingestion.extract(path, ".docx"), [expected])
        result = ingestion.extract_chunks(path, ".docx", "doc_order")
        self.assertEqual(result["char_count"], len(expected))
        self.assertEqual(result["chunks"][0][0], expected)

    def test_ordered_text_drives_chunk_offsets_ids_and_hashes(self) -> None:
        intro = "A" * 993 + "é🙂"
        middle = "M" * 1190

        def build(document):
            document.add_paragraph(intro)
            self.add_table(document, [("TABLE_BOUNDARY_MARK", "CELL_BOUNDARY_MARK")])
            document.add_paragraph(middle)
            self.add_table(document, [("SECOND_TABLE_MARK", "SECOND_CELL_MARK")])
            document.add_paragraph("FINAL_BOUNDARY_MARK")

        path = self.save_document(build)
        expected = "\n".join(
            [
                intro,
                "TABLE_BOUNDARY_MARK | CELL_BOUNDARY_MARK",
                middle,
                "SECOND_TABLE_MARK | SECOND_CELL_MARK",
                "FINAL_BOUNDARY_MARK",
            ]
        )
        result = ingestion.extract_chunks(path, ".docx", "doc_boundary")

        self.assertEqual(result["char_count"], len(expected))
        self.assertEqual(ingestion.extract(path, ".docx"), [expected])
        for number, (text, metadata) in enumerate(result["chunks"]):
            start = number * ingestion.CHUNK_STEP
            piece = expected[start : start + ingestion.CHUNK_SIZE]
            self.assertEqual(text, piece)
            self.assertEqual(metadata["chunk_id"], f"doc_boundary:{ingestion.VERSION}:{number}")
            self.assertEqual(metadata["chunk_number"], number)
            self.assertEqual(metadata["start"], start)
            self.assertEqual(metadata["end"], start + len(piece))
            self.assertEqual(
                metadata["content_sha256"], hashlib.sha256(piece.encode()).hexdigest()
            )

    def test_paragraph_table_and_empty_paragraph_semantics_are_preserved(self) -> None:
        cases = (
            (
                "paragraph-only",
                lambda document: (
                    document.add_paragraph("FIRST"),
                    document.add_paragraph(""),
                    document.add_paragraph("THIRD"),
                ),
                "FIRST\n\nTHIRD",
            ),
            (
                "table-only",
                lambda document: self.add_table(
                    document, [("ROW_ONE_A", "ROW_ONE_B"), ("ROW_TWO_A", "ROW_TWO_B")]
                ),
                "ROW_ONE_A | ROW_ONE_B\nROW_TWO_A | ROW_TWO_B",
            ),
        )
        for label, build, expected in cases:
            with self.subTest(label=label):
                path = self.save_document(build)
                self.assertEqual(ingestion.extract(path, ".docx"), [expected])
                result = ingestion.extract_chunks(path, ".docx", "doc_shape")
                self.assertEqual(result["chunks"][0][0], expected)

    def test_table_first_last_merged_multiline_and_nested_semantics(self) -> None:
        def build(document):
            first = document.add_table(rows=1, cols=2)
            merged = first.cell(0, 0).merge(first.cell(0, 1))
            merged.text = "MERGED\nLINES"
            nested = merged.add_table(rows=1, cols=1)
            nested.cell(0, 0).text = "NESTED_SHOULD_NOT_EXPAND"
            document.add_paragraph("CENTER")
            self.add_table(document, [("LAST_A", "LAST_B")])

        path = self.save_document(build)
        expected = (
            "MERGED\nLINES\n | MERGED\nLINES\n\n"
            "CENTER\n"
            "LAST_A | LAST_B"
        )
        self.assertEqual(ingestion.extract(path, ".docx"), [expected])
        result = ingestion.extract_chunks(path, ".docx", "doc_complex")
        self.assertEqual(result["chunks"][0][0], expected)
        self.assertNotIn("NESTED_SHOULD_NOT_EXPAND", expected)

    def test_empty_and_corrupt_docx_are_rejected_in_both_paths(self) -> None:
        empty = self.save_document(lambda document: None)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        corrupt = Path(temporary.name) / "corrupt.docx"
        corrupt.write_bytes(b"not a ZIP-backed DOCX")

        for label, path, message in (
            ("empty", empty, "No readable text"),
            ("corrupt", corrupt, "not DOCX"),
        ):
            with self.subTest(label=label, path="extract"):
                with self.assertRaisesRegex(ingestion.ImportFailure, message):
                    ingestion.extract(path, ".docx")
            with self.subTest(label=label, path="extract_chunks"):
                with self.assertRaisesRegex(ingestion.ImportFailure, message):
                    ingestion.extract_chunks(path, ".docx", "doc_invalid")

    def test_ordered_docx_still_obeys_extracted_character_limit(self) -> None:
        def build(document):
            document.add_paragraph("BEFORE")
            self.add_table(document, [("TABLE", "VALUE")])
            document.add_paragraph("AFTER")

        path = self.save_document(build)
        with mock.patch.object(ingestion, "MAX_EXTRACTED_CHARS", 10):
            with self.assertRaisesRegex(ingestion.ImportFailure, "resource limit"):
                ingestion.extract_chunks(path, ".docx", "doc_limited")
            with self.assertRaisesRegex(ingestion.ImportFailure, "resource limit"):
                ingestion.extract(path, ".docx")

    def test_full_import_preserves_source_identity_and_ordered_provenance(self) -> None:
        def build(document):
            document.add_paragraph("IMPORT_BEFORE_MARK")
            self.add_table(document, [("IMPORT_TABLE_A", "IMPORT_TABLE_B")])
            document.add_paragraph("IMPORT_AFTER_MARK")

        path = self.save_document(build)
        raw = path.read_bytes()
        expected = (
            "IMPORT_BEFORE_MARK\n"
            "IMPORT_TABLE_A | IMPORT_TABLE_B\n"
            "IMPORT_AFTER_MARK"
        )
        memory_root = Path(path.parent) / "memory.json"
        memory = MemoryCore(
            filepath=str(memory_root),
            enable_timeline_logging=False,
            enable_vector_search=False,
        )
        library = ingestion.DocumentLibrary(memory)

        receipt = library.import_bytes("ordered.docx", raw)

        expected_hash = hashlib.sha256(raw).hexdigest()
        self.assertEqual(receipt["source_id"], "doc_" + expected_hash)
        self.assertEqual(receipt["sha256"], expected_hash)
        self.assertEqual(receipt["char_count"], len(expected))
        self.assertEqual((library.root / receipt["managed_copy"]).read_bytes(), raw)
        chunk_entries = [
            entry for entry in memory.memory_log
            if entry.get("category") == "document_chunk"
        ]
        self.assertEqual(len(chunk_entries), 1)
        self.assertEqual(chunk_entries[0]["thought"], expected)
        metadata = chunk_entries[0]["metadata"]
        self.assertEqual(metadata["source_id"], receipt["source_id"])
        self.assertEqual(metadata["start"], 0)
        self.assertEqual(metadata["end"], len(expected))
        self.assertEqual(
            metadata["content_sha256"], hashlib.sha256(expected.encode()).hexdigest()
        )


if __name__ == "__main__":
    unittest.main()
