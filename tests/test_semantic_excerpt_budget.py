"""Real saved approved links and fresh contained model payloads; offline generator."""
import ast
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import types
from typing import Any, Dict, Optional
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
QUESTION = 'Which coating did we decide on?'
SOURCE = '選択済みの青色塗料。' * 160


class SemanticExcerptBudgetTests(unittest.TestCase):
    def setUp(self):
        if 'project_guardian' not in sys.modules:
            modules = patch.dict(sys.modules)
            modules.start()
            self.addCleanup(modules.stop)
            package = types.ModuleType('project_guardian')
            package.__path__ = [str(ROOT / 'project_guardian')]
            sys.modules['project_guardian'] = package
        from project_guardian import local_memory_chat as chat
        from project_guardian import restricted_runtime_adapter as runtime
        self.chat = chat
        self.runtime = runtime
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'memory.json'
        self.headers = {'X-Elysia-Identity': 'dashboard-operator',
                        'X-Elysia-Token': 'offline-fixture'}

    def adapter(self):
        r = self.runtime
        return r.RestrictedRuntimeAdapter(principals=[
            r.LocalPrincipal('dashboard-operator', 'offline-fixture', r.OPERATOR_FACT_PERMISSIONS)
        ], memory_filepath=str(self.path))

    def save(self, text, *, alias='coating', project=None, state='selected_existing', fact_id=None):
        r = self.runtime
        links = [{'concept': '#finish_choice', 'aliases': [alias], 'state': state,
                  **({'project_id': project} if project else {})}]
        path = r.API_PREFIX + '/facts'
        if fact_id:
            path += '/' + fact_id + '/corrections'
        response = self.adapter().handle('POST', path, self.headers, {
            'statement': text, r.SEMANTIC_LINKS_FIELD: links})
        self.assertEqual(response.status, 200 if fact_id else 201, response.body)
        return response.body['fact']['fact_id']

    def invoke(self, question=QUESTION):
        from project_guardian.conversation_continuity import ConversationStore
        # Compile the exact dashboard method with HTTP envelope only shimmed.
        tree = ast.parse((ROOT / 'project_guardian/ui_control_panel.py').read_text(encoding='utf-8'))
        method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                      and n.name == '_contained_local_model_chat')
        helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name in ('_is_loopback_addr', '_normalize_loopback_addr')]
        scope = dict(ipaddress=ipaddress, Optional=Optional, Dict=Dict, Any=Any,
                     os=os, json=json, logger=logging.getLogger('offline'),
                     _LOOPBACK_HOSTS=frozenset(('127.0.0.1','localhost','::1')),
                     _DASHBOARD_OPERATOR_IDENTITY='dashboard-operator',
                     jsonify=lambda x: x, request=types.SimpleNamespace(remote_addr='127.0.0.1'))
        exec(compile(ast.Module(helpers+[method], type_ignores=[]), 'exact ui source', 'exec'), scope)
        adapter = self.adapter()
        panel = types.SimpleNamespace(
            _conversation_store=lambda: ConversationStore(self.path.parent/'conversations'),
            _restricted_adapter=lambda: adapter, _dashboard_operator_token=lambda: 'offline-fixture')
        before = self.path.read_bytes()
        captured = []

        def offline_request(method, path, payload=None):
            if (method, path) == ("GET", "/api/tags"):
                return {"models": [{"name": "fixture"}]}
            if (method, path) == ("POST", "/api/show"):
                return {"model_info": {"general.architecture": "fixture"}}
            if (method, path) == ("POST", "/api/chat"):
                captured.append(payload["messages"])
                return {"done": True, "model": "fixture",
                        "message": {"content": json.dumps({"answer": "Offline capture"})}}
            raise AssertionError((method, path))

        with patch.dict(os.environ, {'ELYSIA_LOCAL_MODEL':'fixture','ELYSIA_CONTEXT_BUDGET_TOKENS':'8192'}), patch.object(
                self.chat.LocalOllama, '_request', side_effect=offline_request), patch(
                'socket.create_connection', side_effect=AssertionError('network prohibited')), patch(
                'http.client.HTTPConnection.connect', side_effect=AssertionError('network prohibited')):
            response = scope['_contained_local_model_chat'](
                panel, question, operator_headers=self.headers, allow_calculator=False)
            self.assertIsInstance(response, dict, response)
            self.assertTrue(response['success'], response)
            self.assertEqual(len(captured), 1)
        messages = captured[0]
        self.last_prompt_bytes = len(self.chat.canonical(messages).encode())
        self.assertLessEqual(self.last_prompt_bytes, self.chat.PROMPT_BYTE_CAP)
        payload = json.loads(messages[1]['content'])
        bundle = payload['context_bundle']
        self.assertEqual(payload['recent_conversation'], [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(response['memory_written'])
        self.assertEqual(response['tools_executed'], [])
        self.assertLessEqual(len(bundle['evidence']), self.chat.EVIDENCE_ITEM_CAP)
        self.assertLessEqual(len(self.chat.canonical(bundle['evidence']).encode()), self.chat.EVIDENCE_BYTE_CAP)
        self.assertEqual(bundle['bundle_sha256'], self.sha(self.chat.canonical(
            {k:v for k,v in bundle.items() if k != 'bundle_sha256'})))
        return bundle, messages[0]['content'], response

    @staticmethod
    def sha(text):
        return hashlib.sha256(text.encode()).hexdigest()

    def test_exact_unicode_alias_and_lexical_correction(self):
        fact = self.save(SOURCE)
        self.assertEqual(len(SOURCE), 1600)
        # Diagnostic only: prove ranked evidence exists and exceeds real cap.
        with patch.object(self.chat, 'EVIDENCE_BYTE_CAP', 20000):
            full = self.chat.build_context_from_adapter(self.adapter(), QUESTION, {})
        self.assertEqual(len(self.chat.canonical(full['evidence']).encode()), 10069)
        bundle, system, _ = self.invoke()
        self.assertEqual(len(bundle['evidence']), 1)
        e = bundle['evidence'][0]; h = e['highlights'][0]
        self.assertEqual(e['source_id'], fact)
        self.assertEqual(e['revision'], 1)
        self.assertEqual(e['source_sha256'], self.sha(SOURCE))
        self.assertEqual(e['matched_tokens'], [])
        self.assertEqual(e['recall_reasons'][0]['matched_alias'], 'coating')
        self.assertTrue(h['excerpted'])
        self.assertEqual(h['excerpt_basis'], 'approved_source_alias')
        self.assertTrue(SOURCE.startswith(h['text'].removesuffix('…')))
        self.assertEqual(h['original_chars'], len(SOURCE))
        self.assertEqual(h['excerpt_chars'], len(h['text']))
        self.assertEqual(h['excerpt_sha256'], self.sha(h['text']))
        self.assertIn('source-level', system)
        self.assertFalse(bundle['no_memory_support'])
        # Correction and restart preserve the previous lexical path.
        revision = SOURCE + ' coating'
        self.save(revision, fact_id=fact)
        bundle, _, _ = self.invoke()
        e = bundle['evidence'][0]; h = e['highlights'][0]
        self.assertEqual(e['source_id'], fact)
        self.assertEqual(e['revision'], 2)
        self.assertEqual(e['source_sha256'], self.sha(revision))
        self.assertIn('coating', h['text'])
        self.assertEqual(h['excerpt_sha256'], self.sha(h['text']))
        self.assertNotEqual(h.get('excerpt_basis'), 'approved_source_alias')

    def test_full_alias_item_fits_evidence_but_not_serialized_prompt(self):
        source = SOURCE[:1400]
        fact = self.save(source)
        original = self.chat.build_context_from_adapter(self.adapter(), QUESTION, {})
        self.assertEqual(len(self.chat.canonical(original["evidence"]).encode()), 8869)
        original_evidence = original["evidence"][0]
        self.assertNotIn("excerpt_basis", original_evidence["highlights"][0])
        b, system, response = self.invoke()
        self.assertEqual(len(b["evidence"]), 1)
        e = b["evidence"][0]
        h = e["highlights"][0]
        self.assertEqual(e["source_id"], fact)
        self.assertEqual(e["revision"], 1)
        self.assertEqual(e["source_sha256"], self.sha(source))
        self.assertEqual(e["matched_tokens"], [])
        self.assertEqual(e["recall_reasons"], original_evidence["recall_reasons"])
        self.assertEqual(h["highlight_id"], original_evidence["highlights"][0]["highlight_id"])
        self.assertEqual(h["original_chars"], 1400)
        self.assertTrue(h["excerpted"])
        self.assertEqual(h["excerpt_basis"], "approved_source_alias")
        self.assertTrue(source.startswith(h["text"].removesuffix("…")))
        self.assertEqual(h["excerpt_chars"], len(h["text"]))
        self.assertEqual(h["excerpt_sha256"], self.sha(h["text"]))
        self.assertIn("source-level", system)
        self.assertFalse(b["no_memory_support"])
        self.assertEqual(response["evidence_supplied"], b["evidence"])
        self.assertEqual(response["bundle_sha256"], b["bundle_sha256"])

    def test_small_alias_and_full_item_omission(self):
        small = "Client selected opaque acrylic."
        fact = self.save(small)
        b, _, _ = self.invoke()
        self.assertEqual(b["evidence"][0]["source_id"], fact)
        self.assertEqual(b["evidence"][0]["highlights"][0]["text"], small)
        self.assertNotIn("excerpted", b["evidence"][0]["highlights"][0])
        # Correction to a single unbroken token fits initial evidence but not
        # the prompt and has no safe prefix. Explicit omission, not absence.
        self.save("青" * 1400, fact_id=fact)
        b, _, response = self.invoke()
        self.assertEqual(b["evidence"], [])
        self.assertEqual(b["evidence_budget"]["omitted_items"], 1)
        self.assertFalse(b["no_memory_support"])
        self.assertIn("incomplete", response["reply"])

    def test_full_alias_multi_source_pressure_preserves_lexical(self):
        question = "Which coating?"
        lexical_text = "Coating chosen: synthetic acrylic."
        lexical = self.save(lexical_text)
        sources = {self.save(SOURCE[:650].replace("青色", color)):
                   SOURCE[:650].replace("青色", color)
                   for color in ("赤色", "緑色")}
        initial = self.chat.build_context_from_adapter(self.adapter(), question, {})
        self.assertEqual(len(initial["evidence"]), 3)
        self.assertTrue(all("excerpted" not in e["highlights"][0] for e in initial["evidence"]))
        b, _, response = self.invoke(question)
        self.assertEqual(b["evidence"][0]["source_id"], lexical)
        self.assertEqual(b["evidence"][0]["highlights"][0]["text"], lexical_text)
        self.assertNotIn("excerpted", b["evidence"][0]["highlights"][0])
        self.assertGreater(len(b["evidence"]), 1)
        for e in b["evidence"][1:]:
            original = sources[e["source_id"]]
            h = e["highlights"][0]
            self.assertEqual(e["source_sha256"], self.sha(original))
            self.assertEqual(e["matched_tokens"], [])
            if h.get("excerpted"):
                self.assertEqual(h["original_chars"], len(original))
                self.assertTrue(original.startswith(h["text"].removesuffix("…")))
                self.assertEqual(h["excerpt_sha256"], self.sha(h["text"]))
        self.assertEqual(response["evidence_supplied"], b["evidence"])

    def test_no_safe_excerpt_distinguished_from_no_match(self):
        # One enormous unbroken token has no safe complete-word prefix.
        self.save('青' * 1700)
        b, system, response = self.invoke()
        self.assertEqual(b['evidence'], [])
        self.assertFalse(b['no_memory_support'])
        self.assertEqual(b['evidence_budget']['status'], 'incomplete')
        self.assertEqual(b['evidence_budget']['omitted_items'], 1)
        self.assertIn('budget', system)
        self.assertIn('incomplete', response['reply'].casefold())
        b, _, response = self.invoke('Imaginary zephyr price?')
        self.assertTrue(b['no_memory_support'])
        self.assertNotIn('evidence_budget', b)
        self.assertNotIn('incomplete', response['reply'].casefold())

    def test_multi_item_pressure_project_isolation_and_quarantine(self):
        ids = [self.save(SOURCE.replace('青色', color), project='cedar_deck')
               for color in ('赤色','緑色','黄色','白色')]
        other = self.save(SOURCE, project='river_deck')
        pending = self.save(SOURCE, project='cedar_deck', state='candidate_proposed')
        duplicate = self.save(SOURCE.replace('青色','赤色'), project='cedar_deck')
        b, _, response = self.invoke('Which coating for project cedar deck?')
        self.assertGreater(len(b['evidence']), 0)
        self.assertLess(len(b['evidence']), 4)
        self.assertEqual(b['evidence_budget']['status'], 'incomplete')
        self.assertIn('incomplete', response['reply'].casefold())
        self.assertTrue(all(e['source_id'] in ids + [duplicate] and e['project_ids'] == ['cedar_deck']
                            for e in b['evidence']))
        self.assertFalse({other, pending} & {e['source_id'] for e in b['evidence']})
        self.assertEqual(len({e['source_sha256'] for e in b['evidence']}), len(b['evidence']))
        self.assertTrue(all(e['highlights'][0]['excerpt_basis'] == 'approved_source_alias'
                            for e in b['evidence']))


    def test_prompt_cap_omission_and_approved_document_trust(self):
        from project_guardian.document_ingestion import DocumentLibrary
        # A fresh restart with a known approved alias still uses the actual
        # transport's double-serialized prompt cap, independently of 10k evidence.
        self.save(SOURCE)
        self.invoke('Unrelated imaginary zephyr price?')
        cap = self.last_prompt_bytes + 1000
        with patch.object(self.chat, 'PROMPT_BYTE_CAP', cap):
            b, _, response = self.invoke()
        self.assertEqual(b['evidence'], [])
        self.assertEqual(b['evidence_budget']['omitted_items'], 1)
        self.assertFalse(b['no_memory_support'])
        self.assertIn('incomplete', response['reply'])
        raw = ('選択済みの青色塗料。' * 90).encode()
        lib = DocumentLibrary(self.adapter().memory)
        receipt = lib.import_bytes('decision.txt', raw, approval={
            'preview_sha256': hashlib.sha256(raw).hexdigest(),
            'links': [{'concept': '#finish_choice', 'aliases': ['surface treatment'],
                       'state': 'selected_existing'}],
        }, approving_actor='dashboard-operator')
        b, _, _ = self.invoke('Which surface treatment?')
        self.assertEqual(len(b['evidence']), 1)
        e = b['evidence'][0]
        self.assertEqual(e['source_id'], receipt['source_id'])
        self.assertEqual(e['source_sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(e['trust'], 'untrusted_document')
        self.assertEqual(e['matched_tokens'], [])
        self.assertEqual(e['recall_reasons'][0]['matched_alias'], 'surface treatment')
        (lib.root / receipt['managed_copy']).write_bytes(b'changed')
        b, _, _ = self.invoke('Which surface treatment?')
        self.assertEqual(b['evidence'], [])
        self.assertTrue(b['no_memory_support'])


if __name__ == '__main__':
    unittest.main()
