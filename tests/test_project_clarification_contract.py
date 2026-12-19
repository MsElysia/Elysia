"""Host clarification should give instructions the existing retrieval can honor."""
import unittest

import test_fact_association_circuit as circuit
import test_structured_memory_answer as fixtures


class ProjectClarificationContract(unittest.TestCase):
    setUpClass = classmethod(fixtures.StructuredMemoryAnswerChat.setUpClass.__func__)
    setUp = fixtures.StructuredMemoryAnswerChat.setUp
    store = fixtures.StructuredMemoryAnswerChat.store
    ask_wire = fixtures.StructuredMemoryAnswerChat.ask_wire

    def exercise(self, concept, alias, first, second, target_project, other_project):
        facts = []
        for statement, project in ((first, target_project), (second, other_project)):
            response = self.adapter.handle("POST", self.facts, circuit.HEADERS, {
                "statement": statement,
                circuit.FIELD: [{"concept": concept, "aliases": [alias],
                                 "project_id": project, "state": "selected_existing"}],
            })
            self.assertEqual(response.status, 201, response.body)
            facts.append(response.body["fact"])
        target, other = facts
        question = f"Which {alias} did we decide on?"
        proposal = {"answer": target["statement"], "citations": [
            {"source_id": target["fact_id"], "revision": target["revision"]}]}

        def abstains(query, expected):
            response, saved = self.ask_wire(query, lambda _: proposal)
            self.assertEqual(response["kind"], "memory_abstention")
            self.assertFalse(response["answer_sources"])
            self.assertFalse(saved.get("source_references"))
            self.assertEqual({r["source_id"] for r in response["evidence_supplied"]}, expected)
            return response["reply"]

        clarification = abstains(question, {target["fact_id"], other["fact_id"]})
        # Same conversation, short answer cannot renew the original query.
        abstains(f"Project {target_project}", set())
        full = f"Which {alias} did we decide on for project {target_project}?"
        result, saved = self.ask_wire(full, lambda _: proposal)
        self.assertEqual(result["reply"], target["statement"])
        self.assertEqual([(r["source_id"], r["revision"]) for r in result["evidence_supplied"]],
                         [(target["fact_id"], target["revision"])])
        self.assertEqual([(r["source_id"], r["revision"]) for r in result["answer_sources"]],
                         [(target["fact_id"], target["revision"])])
        self.assertEqual(saved["source_references"][0]["revision"], str(target["revision"]))
        # A separate conversation must not inherit the previous project's scope.
        self.cid = self.store().create()["conversation_id"]
        abstains(question, {target["fact_id"], other["fact_id"]})
        self.assertIn("repeat your original question", clarification.lower())
        self.assertIn("project [name]", clarification.lower())

    def test_laboratory(self):
        self.exercise("sample_vessel", "specimen holder", "Technician selected glass vials.",
                      "Technician selected ceramic cups.", "linden", "spruce")

    def test_theater(self):
        self.exercise("stage_cover", "scenic backdrop", "Director selected crimson drapes.",
                      "Director selected indigo curtains.", "solstice", "equinox")

    def test_landscaping(self):
        self.exercise("ground_finish", "surface treatment", "Groundskeeper selected bark mulch.",
                      "Groundskeeper selected pea gravel.", "meadow", "orchard")


if __name__ == "__main__":
    unittest.main()
