"""Reviewed same-text association updates on the real disposable memory/chat path."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_fact_association_circuit as circuit
import test_structured_memory_answer as fixtures

FIELD = circuit.FIELD
HEADERS = circuit.HEADERS
ROOT = Path(__file__).resolve().parents[1]


class FactAssociationRevision(unittest.TestCase):
    setUpClass = classmethod(fixtures.StructuredMemoryAnswerChat.setUpClass.__func__)
    setUp = fixtures.StructuredMemoryAnswerChat.setUp
    store = fixtures.StructuredMemoryAnswerChat.store
    other = fixtures.StructuredMemoryAnswerChat.other
    ask = circuit.FactAssociationCircuit.ask
    ask_wire = fixtures.StructuredMemoryAnswerChat.ask_wire

    def save(self, statement, links=None):
        body = {"statement": statement}
        if links is not None:
            body[FIELD] = links
        response = self.adapter.handle("POST", self.facts, HEADERS, body)
        self.assertEqual(response.status, 201, response.body)
        return response.body["fact"]

    def correction(self, fact, statement=None, links=None):
        body = {"statement": fact["statement"] if statement is None else statement,
                "expected_revision": fact["revision"],
                "expected_statement": fact["statement"]}
        if links is not None:
            body[FIELD] = links
        return body

    def submit(self, fact, body, headers=HEADERS):
        return self.adapter.handle("POST", self.facts + "/" + fact["fact_id"] + "/corrections",
                                   headers, body)

    def history(self, fact):
        response = self.adapter.handle("GET", self.facts + "/" + fact["fact_id"] + "/history", HEADERS)
        self.assertEqual(response.status, 200, response.body)
        return response.body["revisions"]

    def link(self, concept="packaging_choice", aliases=("shipping wrap",), **extra):
        return {"concept": concept, "aliases": list(aliases), "state": "selected_existing", **extra}

    def reviewed_form(self, fact, concept, alias, project=""):
        args = {"mode": "correct", "statement": fact["statement"], "fact": fact,
                "approve": True, "concept": concept, "alias": alias, "project": project}
        calls = json.loads(subprocess.check_output(
            ["node", "tests/test_fact_association_ui.js", "--emit"], cwd=ROOT,
            input=json.dumps(args), text=True))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["body"]["expected_statement"], fact["statement"])
        self.assertEqual(calls[0]["body"]["expected_revision"], fact["revision"])
        return calls[0]

    def retrofit(self, first, second, concept, alias, project=""):
        initial = self.save(first)
        corrected = self.submit(initial, self.correction(initial, second))
        self.assertEqual(corrected.status, 200, corrected.body)
        fact = corrected.body["fact"]
        query = f"Which {alias} did we decide on?"
        self.ask("fixture", query, fact, False)
        call = self.reviewed_form(fact, concept, alias, project)
        result = self.adapter.handle("POST", call["url"], call["headers"], call["body"])
        self.assertEqual(result.status, 200, result.body)
        self.assertTrue(result.body["persistence_verified"])
        latest = result.body["fact"]
        self.assertEqual((latest["fact_id"], latest["revision"], latest["statement"]),
                         (initial["fact_id"], 3, second))
        self.assertEqual(latest["previous_statement"], second)
        self.ask("fixture", f"Which {alias} for project {project.replace('_', ' ')}?" if project else query,
                 latest, True)
        self.assertEqual([x["statement"] for x in self.history(latest)], [first, second, second])
        current = self.adapter.current_fact_snapshots(verify_primary=True)[0]
        self.assertEqual(current[FIELD][0]["source_sha256"], hashlib.sha256(second.encode()).hexdigest())
        self.assertEqual(current[FIELD][0]["revision"], 3)
        # Also reopen in a fresh Python process: actual durable MemoryCore and
        # context selection, no Guardian initializer or transport.
        config = {"path": self.adapter.memory.filepath, "question": (
            f"Which {alias} for project {project.replace('_', ' ')}?" if project else query)}
        code = """
import json, pathlib, sys, types
from unittest.mock import patch
root = pathlib.Path.cwd()
package = types.ModuleType("project_guardian")
package.__path__ = [str(root / "project_guardian")]
sys.modules["project_guardian"] = package
from project_guardian.restricted_runtime_adapter import RestrictedRuntimeAdapter, LocalPrincipal, OPERATOR_FACT_PERMISSIONS
from project_guardian.local_memory_chat import build_context_from_adapter
config = json.loads(sys.stdin.read())
with patch("socket.socket.connect", side_effect=AssertionError("offline only")):
    principal = LocalPrincipal("dashboard-operator", "offline", OPERATOR_FACT_PERMISSIONS)
    adapter = RestrictedRuntimeAdapter(principals=[principal], memory_filepath=config["path"])
    bundle = build_context_from_adapter(adapter, config["question"], {})
    print("RESULT:" + json.dumps(bundle["evidence"]))
"""
        output = subprocess.check_output([sys.executable, "-c", code], cwd=ROOT,
                                         input=json.dumps(config), text=True)
        items = json.loads(next(line[7:] for line in output.splitlines() if line.startswith("RESULT:")))
        self.assertEqual([(row["source_id"], row["revision"]) for row in items],
                         [(latest["fact_id"], 3)])
        return latest

    def test_warehouse(self):
        self.retrofit("Warehouse clerk selected amber packaging.", "Warehouse clerk selected silver packaging.",
                      "packaging_choice", "shipping wrap")

    def test_inventory(self):
        self.retrofit("Inventory auditor counted seven containers.", "Inventory auditor counted nine containers.",
                      "container_count", "bin")

    def test_garden_and_project_isolation(self):
        latest = self.retrofit("Garden bench received amber stain.", "Garden bench received walnut stain.",
                               "finish_choice", "protective coating", "cedar_deck")
        other = self.save("Garden bench received clear stain.",
                          [self.link("finish_choice", ("protective coating",), project_id="river_deck")])
        self.ask("fixture", "Which protective coating for project cedar deck?", latest, True)
        self.ask("fixture", "Which protective coating for project river deck?", other, True)
        # Unknown scope may retain candidates under existing policy, but the
        # host must abstain even if the proposed answer cites a real source.
        self.cid = self.store().create()["conversation_id"]
        result, saved = self.ask_wire("Which protective coating for project unknown deck?",
            lambda _: {"answer": latest["statement"], "citations": [
                {"source_id": latest["fact_id"], "revision": latest["revision"]}]})
        self.assertEqual(result["kind"], "memory_abstention")
        self.assertFalse(result["answer_sources"])
        self.assertFalse(saved.get("source_references"))

    def test_noop_replay_unreviewed_candidate_and_forged_rejected(self):
        fact = self.save("Warehouse clerk selected silver packaging.", [self.link()])
        primary = Path(self.adapter.memory.filepath)
        before = primary.read_bytes()
        valid = self.correction(fact, links=[self.link(aliases=("shipping wrap", "packing film"))])
        for body, status in (
            (self.correction(fact), 400),
            (self.correction(fact, links=[]), 400),
            (self.correction(fact, links=[self.link(aliases=("Shipping Wrap",))]), 400),
            (self.correction(fact, links=[self.link(state="candidate_proposed")]), 400),
            (self.correction(fact, links=[self.link(aliases=("packing film",))]), 400),
            ({k:v for k,v in valid.items() if k != "expected_statement"}, 400),
            ({k:v for k,v in valid.items() if k not in ("expected_revision", "expected_statement")}, 400),
            ({**valid, "expected_revision": True}, 400),
            ({**valid, "expected_revision": 2}, 409),
            ({**valid, "expected_statement": "Previously different wording."}, 409),
            ({**valid, FIELD: [dict(self.link(), revision=2)]}, 400),
        ):
            with self.subTest(body=body):
                response = self.submit(fact, body)
                self.assertEqual(response.status, status, response.body)
                self.assertEqual(primary.read_bytes(), before)
        self.assertEqual(self.submit(fact, valid, {}).status, 401)
        from project_guardian.restricted_runtime_adapter import LocalPrincipal, RestrictedRuntimeAdapter
        limited = RestrictedRuntimeAdapter(
            principals=[LocalPrincipal("reader", "fixture-only", frozenset({"facts.retrieve"}))],
            memory_filepath=str(primary))
        response = limited.handle("POST", self.facts + "/" + fact["fact_id"] + "/corrections",
                                  {"X-Elysia-Identity": "reader", "X-Elysia-Token": "fixture-only"}, valid)
        self.assertEqual(response.status, 403)
        self.assertEqual(primary.read_bytes(), before)
        accepted = self.submit(fact, valid)
        self.assertEqual(accepted.status, 200, accepted.body)
        new = accepted.body["fact"]
        after = primary.read_bytes()
        self.assertEqual(self.submit(fact, valid).status, 409)
        reordered = self.correction(new, links=[self.link(aliases=("packing film", "SHIPPING WRAP"))])
        self.assertEqual(self.submit(new, reordered).status, 400)
        self.assertEqual(primary.read_bytes(), after)
        self.assertEqual(len(self.history(new)), 2)

    def test_candidate_with_new_approval_stays_quarantined(self):
        fact = self.save("Warehouse clerk selected silver packaging.")
        response = self.submit(fact, self.correction(fact, links=[
            self.link(), self.link("candidate_only", ("phantom term",), state="candidate_proposed")
        ]))
        self.assertEqual(response.status, 200, response.body)
        latest = response.body["fact"]
        self.ask("fixture", "Which shipping wrap did we decide on?", latest, True)
        self.ask("fixture", "Which phantom term did we decide on?", latest, False)

    def test_readback_missing_or_incorrect_is_not_success(self):
        fact = self.save("Warehouse clerk selected silver packaging.")
        primary = Path(self.adapter.memory.filepath)
        before = primary.read_bytes()
        body = self.correction(fact, links=[self.link()])
        with patch.object(self.adapter, "_append_event", return_value={}):
            response = self.submit(fact, body)
        self.assertEqual(response.status, 500, response.body)
        self.assertEqual(primary.read_bytes(), before)
        self.assertEqual(len(self.history(fact)), 1)
        original = self.adapter._append_event
        def omit_links(**kwargs):
            kwargs["approved_semantic_links"] = None
            return original(**kwargs)
        with patch.object(self.adapter, "_append_event", side_effect=omit_links):
            response = self.submit(fact, body)
        self.assertEqual(response.status, 500, response.body)
        self.ask("fixture", "Which shipping wrap did we decide on?", fact, False)

    def test_interleaved_write_and_persistence_failure(self):
        fact = self.save("Warehouse clerk selected silver packaging.")
        primary = Path(self.adapter.memory.filepath)
        before = primary.read_bytes()
        body = self.correction(fact, links=[self.link()])
        with patch.object(self.adapter.memory, "_save", side_effect=RuntimeError("synthetic write failure")):
            with self.assertRaises(RuntimeError):
                self.submit(fact, body)
        self.assertEqual(primary.read_bytes(), before)
        self.assertEqual(len(self.history(fact)), 1)

        external = self.other()
        original = self.adapter.memory.verified_primary_snapshot
        def interpose():
            evidence = original()
            response = external.handle("POST", self.facts + "/" + fact["fact_id"] + "/corrections",
                                       HEADERS, {"statement": "Warehouse clerk selected copper packaging."})
            self.assertEqual(response.status, 200, response.body)
            return evidence
        with patch.object(self.adapter.memory, "verified_primary_snapshot", side_effect=interpose):
            refused = self.submit(fact, body)
        # A late generation fence remains a refusal, now expressed through
        # the same safe storage-unavailable API contract rather than escaping.
        self.assertEqual(refused.status, 503, refused.body)
        self.assertFalse(refused.body["ok"])
        self.assertEqual(refused.body["error"], "persistence_unavailable")
        self.assertTrue(self.adapter.memory.persistence_blocked)
        self.adapter = self.other()
        history = self.history(fact)
        self.assertEqual([(x["revision"], x["statement"]) for x in history],
                         [(1, fact["statement"]), (2, "Warehouse clerk selected copper packaging.")])
        self.assertFalse(self.adapter.current_fact_snapshots(verify_primary=True)[0].get(FIELD))


if __name__ == "__main__":
    unittest.main()
