"""Synthetic offline tests. No external requests, models, or application imports."""

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("research_check", HERE / "check.py")
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)
REQUEST = (HERE / "request.json").read_bytes()
PROPOSAL = (HERE / "proposal.json").read_bytes()


def encode(obj):
    return json.dumps(obj, ensure_ascii=True).encode()


class ResearchExchangeTest(unittest.TestCase):
    def setUp(self):
        self.reply = json.loads(PROPOSAL)
        self.packet = self.reply["packet"]

    def reject(self):
        with self.assertRaises(ValueError):
            checker.check(REQUEST, [encode(self.reply)])

    def test_example(self):
        digest = hashlib.sha256(REQUEST).hexdigest()
        self.assertEqual(checker.check(REQUEST, []), digest)
        self.assertEqual(checker.check(REQUEST, [PROPOSAL]), digest)

    def test_two_distinct_reports(self):
        self.reply["kind"] = "finding"
        self.packet["packet_id"] = self.reply["id"] = "another-report"
        self.packet["worker"] = dict(provider="other", role="reviewer", model="unspecified")
        self.packet["checks"][0]["result"] = "fail"
        checker.check(REQUEST, [PROPOSAL, encode(self.reply)])

    def test_model_labels_are_only_claims(self):
        for model in ("llama3.2:3b", "qwen3:4b", "org/model-1", "gpt-ada"):
            self.packet["worker"]["model"] = model
            checker.check(REQUEST, [encode(self.reply)])
        self.packet["worker"]["model"] = "a\nb"
        self.reject()

    def test_byte_preserving_transfer_required(self):
        for raw in (b"\xef\xbb\xbf" + REQUEST, REQUEST.replace(b"\n", b"\r\n")):
            with self.assertRaises(ValueError):
                checker.check(raw, [PROPOSAL])

    def test_contribution_is_a_reference_only(self):
        self.reply["kind"] = "contribution"
        self.reject()
        self.packet.update(commits=["b" * 40], pull_requests=["https://github.com/MsElysia/Elysia/pull/1"])
        checker.check(REQUEST, [encode(self.reply)])
        self.packet["pull_requests"] = ["https://example.invalid/pull/1"]
        self.reject()

    def test_duplicate_id_and_bounds(self):
        for replies in ([PROPOSAL, PROPOSAL], [PROPOSAL] * 17, [b" " * 16384 + PROPOSAL]):
            with self.assertRaises(ValueError):
                checker.check(REQUEST, replies)

    def test_changed_request_same_ids(self):
        with self.assertRaises(ValueError):
            checker.check(REQUEST.replace(b"9 kits", b"8 kits"), [PROPOSAL])

    def test_replies_cannot_authorize(self):
        self.packet["next_recommendation"] = {"action": "continue"}
        self.reject()
        self.packet["next_recommendation"] = {"action": "human_review"}
        self.packet["worker"]["verified"] = True
        self.reject()

    def test_correlation(self):
        for name, value in (("id", "workshop-order-v2"), ("reply_to", "wrong"),
                            ("request_sha256", "0" * 64), ("base_sha", "e" * 40),
                            ("protocol", "2"), ("scope", "private"), ("kind", "dispatch")):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    checker.check(REQUEST, [encode(dict(self.reply, **{name: value}))])

    def test_packet_must_match_envelope(self):
        self.packet["task_id"] = "ELY-TASK-999999"
        self.reject()
        self.packet["task_id"] = "ELY-TASK-294001"
        self.packet["packet_id"] = "wrong"
        self.reject()

    def test_request_remains_advisory(self):
        for name, value in (("risk_class", "repo_write"), ("status", "queued"),
                            ("human_approval_required", 1), ("acceptance_criteria", []),
                            ("source_refs", ["file:///example"]), ("tools", ["publish"])):
            message = json.loads(REQUEST)
            message["packet"][name] = value
            with self.subTest(name=name), self.assertRaises(ValueError):
                checker.check(encode(message), [])

    def test_unknown_and_ambiguous_fields(self):
        for raw in (b"[]", b"\xff", b"{", b'{"kind":"finding",' + PROPOSAL[1:],
                    PROPOSAL.replace(b'"worker": {', b'"worker": {"model":"other",'),
                    PROPOSAL.replace(b'"summary":', b'"approval":true,"summary":')):
            with self.assertRaises(ValueError):
                checker.check(REQUEST, [raw])

    def test_unicode_and_text_limits(self):
        self.packet["summary"] = "Cinco cajas. Fünf Kisten. 五个箱子。"
        checker.check(REQUEST, [encode(self.reply)])
        for text in ("", " ", "x" * 2049, "x\u202ey", "x\ny", "\ud800"):
            self.packet["summary"] = text
            self.reject()

    def test_cli_never_echoes_untrusted_claims(self):
        result = subprocess.run([sys.executable, "-I", str(HERE / "check.py"),
                                 str(HERE / "request.json"), str(HERE / "proposal.json")],
                                capture_output=True, text=True, check=True, timeout=10)
        self.assertIn("Unverified", result.stdout)
        self.assertNotIn("example-review", result.stdout)
        self.assertNotIn("bracket", result.stdout)

    def test_synthetic_arithmetic(self):
        for kits, packs in ((12, 8), (9, 6)):
            self.assertEqual((kits * 3 - 5 + 3) // 4, packs)
        self.assertEqual([2 * bins for bins in (4, 5)], [8, 10])


if __name__ == "__main__":
    unittest.main()
