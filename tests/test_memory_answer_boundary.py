"""No live model, providers, network or operator data. Exercise the final answer path."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ID = "fact_" + "a" * 16
OTHER = "fact_" + "b" * 16
LOOKUP = "Which rate did we save for the workshop?"


def item(text="Workshop rate is 120.", revision=2):
    return {"source_id": ID, "revision": revision, "chunk_id": ID,
            "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "highlights": [{"highlight_id": f"{ID}:r{revision}", "text": text}]}


class AnswerBoundary(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(ROOT), *sys.path]))
        if "project_guardian" not in sys.modules:
            package = types.ModuleType("project_guardian")
            package.__path__ = [str(ROOT / "project_guardian")]
            self.enterContext(patch.dict(sys.modules, project_guardian=package))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        from project_guardian import local_memory_chat as chat
        self.chat = chat
        self.bundle = {"schema": "elysia.local-context.v1", "selection": "current_revision_only",
                       "evidence": [item()], "no_memory_support": False}

    def invoke(self, answer, *, question=LOOKUP, current=None, folder=None):
        scopes = {"local.chat", "memory.read"}
        answers = [json.dumps({"answer": answer})]
        if folder:
            scopes.add("documents.search")
            answers.insert(0, json.dumps({"tool": "local.documents.search", "arguments": {"query": "workshop"}}))
        grant = self.chat.ManualAuthorization("offline", True, True, frozenset(scopes))
        with patch.object(self.chat.LocalOllama, "generate", side_effect=answers) as call:
            out = self.chat.converse_bundle(
                self.bundle, question, grant, self.chat.LocalOllama("fixture"),
                recent=[{"role": "assistant", "content": f"Historical source {OTHER} revision 1"}],
                current_facts=current, document_folder=folder)
        self.assertEqual(call.call_count, len(answers))
        return out

    def withheld(self, answer, **options):
        result = self.invoke(answer, **options)
        self.assertEqual(result["kind"], "memory_abstention")
        self.assertFalse(result["answer_sources"])
        self.assertNotIn("9876", result["answer"])
        self.assertFalse(result["memory_written"])
        return result

    def test_unsupported_unselected_and_mixed_citations(self):
        for ref in [OTHER + " revision 1", ID, ID + " revision 20", ID + " revision 2.5",
                    ID + " rev true", "fact_missing revision 2", ID + "0 revision 2",
                    ID + " revision 2 and " + OTHER + " revision 1", "source_id=missing",
                    ID + " revision 2 and source_id=unknown", "Source fact_missing"]:
            with self.subTest(ref=ref):
                self.withheld("9876 " + ref, question="Hello")

    def test_valid_repeated_reference_is_one_source_and_never_a_verified_fact(self):
        result = self.invoke(f"120. Source {ID} revision 2. [{ID}:r2]")
        self.assertEqual([r["source_id"] for r in result["answer_sources"]], [ID])
        self.assertEqual(result["kind"], "generated_local_model")
        self.assertFalse(result["memory_written"])
        self.assertFalse(result["calculation_verified"])

    def test_malformed_changed_unavailable_or_duplicate_fact(self):
        citation = f"9876. {ID} revision 2"
        current = dict(fact_id=ID, revision=2, statement="Workshop rate is 120.")
        for rows in ([], [dict(current, statement="changed")], [dict(current, revision=True)], [current, current]):
            self.withheld(citation, current=lambda: rows)
        self.withheld(citation, current=lambda: 1 / 0)
        for row in (item(revision=True), dict(item(), highlights=[]), dict(item(), trust="untrusted_document")):
            self.bundle["evidence"] = [row]
            self.withheld(citation)

    def test_evidence_omitted_at_final_prompt_fit_cannot_be_cited(self):
        row = item("青" * 1400)
        row.update(matched_tokens=[], recall_reasons=[{"type": "approved_semantic_tag"}])
        self.bundle["evidence"] = [row]
        with patch.object(self.chat, "PROMPT_BYTE_CAP", 11000):
            answer = self.withheld(f"9876. {ID} revision 2")
        self.assertEqual(answer["evidence_supplied"], [])
        self.assertIn("incomplete", answer["answer"])
        self.assertIn("not proof of absence", answer["answer"])

    def test_personal_claims_ambiguity_and_ordinary_questions(self):
        self.withheld("You told me 9876.", question="Say hello")
        self.withheld("9876", question="What was the price I saved for the workshop?")
        self.bundle["project_ambiguity"] = {"requires_clarification": True}
        out = self.withheld(f"9876. {ID} revision 2")
        self.assertIn("project", out["answer"].lower())
        for question in ("How does computer memory work?", "How do I save a file?", "Write a poem"):
            self.assertEqual(self.invoke("Ordinary reply", question=question)["answer"], "Ordinary reply")

    def test_direct_lookup_numbers_must_appear_in_cited_text(self):
        self.bundle["evidence"].append(dict(item("Unused rate is 9876."), source_id=OTHER, chunk_id=OTHER))
        for number in ("9876", "12", "1200", "120.5", "-120", "2", "120e3"):
            with self.subTest(number=number):
                self.withheld(f"The saved rate was {number}. {ID} revision 2")
        self.withheld(f"You told me 9876. {ID} revision 2", question="Hello")
        self.bundle["evidence"] = [item("Workshop variance was -7.5 percent.")]
        reply = f"Variance was -7.5 percent. {ID} revision 2"
        self.assertEqual(self.invoke(reply)["answer"], reply)
        self.withheld(f"Variance was 7.5 percent. {ID} revision 2")
        self.assertEqual(self.invoke("Try 9876.", question="Pick a number")["answer"], "Try 9876.")

    def test_ordinary_identifiers_are_not_source_claims(self):
        answer = "Use doc_path for the file path and fact_table for the table."
        self.assertEqual(self.invoke(answer, question="Explain my Python variables")["answer"], answer)

    def test_document_source_and_exact_chunk_numeric_scope(self):
        source = "doc_" + "a" * 64
        a, b = (f"{source}:document-v1:{i}" for i in (0, 1))
        def doc(chunk, text):
            return dict(item(text, revision=1), source_id=source, chunk_id=chunk,
                        trust="untrusted_document")
        rows = [doc(a, "Workshop rate is 120."), doc(b, "Workshop quantity is 42.")]
        self.bundle["evidence"] = rows
        result = self.invoke(f"120 and 42. Source {source} revision 1.")
        self.assertEqual([r["chunk_id"] for r in result["answer_sources"]], [a, b])
        result = self.invoke(f"120. Source {a} revision 1.")
        self.assertEqual([r["chunk_id"] for r in result["answer_sources"]], [a])
        result = self.invoke(f"120 and 42. {a} revision 1 and {b} revision 1.")
        self.assertEqual([r["chunk_id"] for r in result["answer_sources"]], [a, b])
        for invalid in [
            f"42. {a} revision 1", f"9876. {source} revision 1",
            f"120. {source}:document-v1:2 revision 1",
            f"120. {a} revision 2", f"120. {source}:document-v1:01 revision 1",
            f"120. {source} revision 1 and {source}:document-v1:2 revision 1",
            f"120. {source} revision 1 and chunk_id=missing",
            f"120. {source} revision 1 and doc_missing:document-v1:1 revision 1",
        ]:
            with self.subTest(invalid=invalid):
                self.withheld(invalid)
        for malformed in [rows + [rows[0]], [rows[0], dict(rows[1], trust="fact")],
                          [rows[0], dict(rows[1], chunk_id="doc_" + "b"*64 + ":document-v1:1")]]:
            self.bundle["evidence"] = malformed
            self.withheld(f"120. {source} revision 1")

    def test_code_annotation_does_not_exempt_memory_or_mixed_citations(self):
        q = "Explain Python annotation source_id: int"
        answer = "source_id: int declares an integer source identifier."
        self.assertEqual(self.invoke(answer, question=q)["answer"], answer)
        for invalid in [
            "source_id: int revision 1", "source_id=missing",
            f"source_id: int and {OTHER} revision 1",
            f"source_id: int and {ID} revision 2",
            "The saved price was 9876. source_id: int",
        ]:
            self.withheld(invalid, question=q)
        self.withheld("source_id: int", question=LOOKUP)

    def test_folder_answer_cannot_import_a_fact_from_the_first_prompt(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "event.txt").write_text("Workshop starts at seven.", encoding="utf-8")
            out = self.invoke(f"9876 from {ID} revision 2", question="Search the workshop file", folder=folder)
        self.assertNotIn("9876", out["answer"])
        self.assertIn("event.txt", out["answer"])
        self.assertEqual(out["tools_executed"][0]["match_count"], 1)
        self.assertTrue(out["document_search_verified"])
        self.assertFalse(out["answer_sources"])


if __name__ == "__main__":
    unittest.main()
