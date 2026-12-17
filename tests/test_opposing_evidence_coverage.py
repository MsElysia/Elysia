"""Bounded relevant-source coverage, not contradiction or authority detection."""
import contextlib
import hashlib
import io
import unittest
import test_structured_memory_answer as fixture_module

class OpposingEvidenceCoverage(unittest.TestCase):
    setUpClass = classmethod(fixture_module.StructuredMemoryAnswerChat.setUpClass.__func__)
    setUp = fixture_module.StructuredMemoryAnswerChat.setUp
    store = fixture_module.StructuredMemoryAnswerChat.store
    other = fixture_module.StructuredMemoryAnswerChat.other
    ask_wire = fixture_module.StructuredMemoryAnswerChat.ask_wire

    def replay(self, event, other_text=None, *, distractor=False, corrupt=False, topic=None):
        from project_guardian.document_ingestion import DocumentLibrary
        from project_guardian.local_memory_chat import canonical, EVIDENCE_BYTE_CAP
        library = DocumentLibrary(self.adapter.memory)
        sources = {}
        topic = topic or f"Meridian {event} room"
        with contextlib.redirect_stdout(io.StringIO()):
            for number in range(10, 22):
                passage = (other_text or f"{topic}: River record {number}") if number == 11 else f"{topic}: Cedar record {number}"
                raw = passage.encode()
                sources[number] = (library.import_bytes(f"record-{number}.txt", raw)["source_id"], raw)
            duplicate = library.import_bytes("copy.txt", sources[10][1])
            self.assertEqual(duplicate["source_id"], sources[10][0])
            if distractor:
                unrelated = library.import_bytes("unrelated.txt", f"Meridian {event+1000} room: Ocean record 99".encode())["source_id"]
            else:
                unrelated = None
            if corrupt:
                receipt = next(r for r in library.receipts() if r["source_id"] == sources[11][0])
                (library.root / receipt["managed_copy"]).write_bytes(b"Changed original")
            self.adapter = self.other()
        captured = []
        def proposal(bundle):
            captured.append(bundle)
            return {"answer": "I can compare the supplied passages."}
        result, _ = self.ask_wire(topic, proposal)
        evidence = captured[0]["evidence"]
        self.assertLessEqual(len(evidence), 4)
        self.assertLessEqual(len(canonical(evidence).encode()), EVIDENCE_BYTE_CAP)
        self.assertEqual(len({r["source_id"] for r in evidence}), len(evidence))
        for row in evidence:
            self.assertEqual(row["revision"], 1)
            self.assertEqual(row["trust"], "untrusted_document")
            self.assertIn(row["source_id"], {s for s, _ in sources.values()})
            self.assertEqual(row["source_sha256"], next(hashlib.sha256(raw).hexdigest() for source, raw in sources.values() if source == row["source_id"]))
        if unrelated:
            self.assertNotIn(unrelated, {r["source_id"] for r in evidence})
        self.assertTrue(evidence)
        self.assertTrue(any(sources[n][0] in {r["source_id"] for r in evidence} for n in sources if n != 11))
        self.assertFalse(captured[0].get("project_ambiguity"))
        return sources[11][0] in {r["source_id"] for r in evidence}

    def test_event_100(self):
        self.assertTrue(self.replay(100))

    def test_event_101(self):
        self.assertTrue(self.replay(101))

    def test_event_102(self):
        self.assertTrue(self.replay(102))

    def test_alternate_wording(self):
        self.assertTrue(self.replay(173, "Meridian 173 now meets in River.", distractor=True))

    def test_corrupt_alternate_excluded(self):
        self.assertFalse(self.replay(100, corrupt=True))

    def test_nonnumeric_topic(self):
        self.assertTrue(self.replay(0, topic="Orchid archive venue"))

    def test_explicit_project_excludes_unscoped_documents(self):
        from project_guardian.document_ingestion import DocumentLibrary
        from project_guardian.restricted_runtime_adapter import SEMANTIC_LINKS_FIELD
        ids = []
        for project in ("cedar_deck", "river_deck"):
            response = self.adapter.handle("POST", self.facts, {
                "X-Elysia-Identity":"dashboard-operator", "X-Elysia-Token":"offline"},
                {"statement": f"Meridian room for {project}.", SEMANTIC_LINKS_FIELD: [
                    {"concept":"#meeting_venue","aliases":["meeting room"],
                     "project_id":project,"state":"selected_existing"}]})
            self.assertEqual(response.status, 201, response.body)
            ids.append(response.body["fact"]["fact_id"])
        DocumentLibrary(self.adapter.memory).import_bytes("unscoped.txt", b"Meridian room for cedar deck.")
        self.adapter = self.other()
        result, _ = self.ask_wire("Meridian room for project cedar deck", lambda _: {"answer":"Please review the selected passage."})
        self.assertEqual([r["source_id"] for r in result["evidence_supplied"]], ids[:1])

    def test_absent_and_ordinary(self):
        for question in ("Unknown hypothetical zephyr", "Hello"):
            result, _ = self.ask_wire(question, lambda _: {"answer":"Hello."})
            self.assertEqual(result["evidence_supplied"], [])
            self.assertEqual(result["answer_sources"], [])

    def numeric_replay(self, event, wrong_event, *, paraphrase=False):
        """Independent TEST's deterministic late-ID distractors and real wire."""
        from project_guardian.document_ingestion import DocumentLibrary
        from project_guardian.local_memory_chat import canonical, EVIDENCE_BYTE_CAP
        library = DocumentLibrary(self.adapter.memory)
        topic = f"Meridian {event} room"
        relevant = {}
        wrong = set()
        with contextlib.redirect_stdout(io.StringIO()):
            for n in range(10, 22):
                passage = (f"Meridian {event} now meets in River." if paraphrase and n == 11
                           else f"{topic}: {'River' if n == 11 else 'Cedar'} record {n}")
                raw = passage.encode()
                source = library.import_bytes(f"source-{n}.txt", raw)["source_id"]
                relevant[source] = (n, raw)
            cutoff = sorted(s.removeprefix("doc_") for s in relevant)[5]
            for i, words in enumerate(("ocean harbor lighthouse", "forest maple woodland",
                                       "mountain summit boulder", "desert cactus oasis",
                                       "island coral lagoon", "prairie grass meadow")):
                for suffix in range(100, 2000):
                    raw = f"Meridian {wrong_event} room: {words} record {suffix}".encode()
                    if hashlib.sha256(raw).hexdigest() > cutoff:
                        break
                else:
                    self.fail("could not construct late-rank synthetic distractor")
                wrong.add(library.import_bytes(f"unrelated-{i}.txt", raw)["source_id"])
            self.adapter = self.other()
        shortlist = DocumentLibrary(self.adapter.memory).search(topic, context_distinct=True)
        result, _ = self.ask_wire(topic, lambda _: {"answer":"I can compare the supplied passages."})
        evidence = result["evidence_supplied"]
        ids = {r["source_id"] for r in evidence}
        self.assertEqual(len(evidence), 4)
        self.assertLessEqual(len(canonical(evidence).encode()), EVIDENCE_BYTE_CAP)
        self.assertFalse(ids & wrong, [(r["source_id"], r["highlights"][0]["text"]) for r in evidence])
        self.assertFalse({r["source_id"] for r in shortlist} & wrong)
        self.assertTrue(any(relevant[source][0] == 11 for source in ids))
        self.assertTrue(all(r["revision"] == 1 and r["source_sha256"] ==
                            hashlib.sha256(relevant[r["source_id"]][1]).hexdigest()
                            for r in evidence))

    def test_one_digit_numeric_anchor(self):
        self.numeric_replay(7, 8)

    def test_two_digit_numeric_anchor(self):
        self.numeric_replay(17, 18)

    def test_three_digit_numeric_anchor(self):
        self.numeric_replay(170, 171)

    def test_two_digit_paraphrase_anchor(self):
        self.numeric_replay(17, 18, paraphrase=True)

    def test_numeric_anchor_is_relevance_not_blanket_filter(self):
        from project_guardian.document_ingestion import DocumentLibrary
        library = DocumentLibrary(self.adapter.memory)
        fallback = library.import_bytes("partial.txt", b"Meridian room details are pending.")["source_id"]
        self.adapter = self.other()
        library = DocumentLibrary(self.adapter.memory)
        # Ordinary explicit document search remains unchanged by the short ID.
        ordinary = library.search("Meridian 7 room")
        self.assertEqual(ordinary, library.search("Meridian room"))
        result, _ = self.ask_wire("Meridian 7 room", lambda _: {"answer":"More details are needed."})
        self.assertEqual([r["source_id"] for r in result["evidence_supplied"]], [fallback])
        self.assertFalse(result["answer_sources"])
