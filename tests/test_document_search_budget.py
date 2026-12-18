"""Offline real imported-document search and budget boundary regressions."""
import ast
import contextlib
import hashlib
import io
import ipaddress
import logging
import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from typing import Any, Dict, Optional
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class DocumentSearchBudgetTests(unittest.TestCase):
    def setUp(self):
        if 'project_guardian' not in sys.modules:
            modules = patch.dict(sys.modules)
            modules.start()
            self.addCleanup(modules.stop)
            package = types.ModuleType('project_guardian')
            package.__path__ = [str(ROOT / 'project_guardian')]
            sys.modules['project_guardian'] = package
        import project_guardian.document_ingestion as ingestion
        from project_guardian.memory import MemoryCore
        self.ingestion = ingestion
        self.MemoryCore = MemoryCore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'memory.json'
        self.lib = ingestion.DocumentLibrary(self.memory())

    def memory(self):
        return self.MemoryCore(str(self.path), enable_timeline_logging=False,
                               enable_vector_search=False)

    def seed(self, count, *, mixed=False):
        if mixed:
            try:
                from reportlab.pdfgen import canvas
                from docx import Document
                import pypdf
            except ImportError as exc:
                self.skipTest(f'real PDF/DOCX dependencies unavailable: {exc}')
        ids = []
        with contextlib.redirect_stdout(io.StringIO()):
            for i in range(count):
                ext = ('.txt', '.pdf', '.docx')[i % 3] if mixed else '.txt'
                content = f'Meridian cobalt compass coating synthetic index {i}'
                if ext == '.txt':
                    raw = content.encode()
                else:
                    buffer = io.BytesIO()
                    if ext == '.pdf':
                        doc = canvas.Canvas(buffer, invariant=1)
                        doc.drawString(50, 750, content)
                        doc.save()
                    else:
                        doc = Document()
                        doc.add_paragraph(content)
                        doc.save(buffer)
                    raw = buffer.getvalue()
                ids.append(self.lib.import_bytes(f'item{i}{ext}', raw)['source_id'])
        return sorted(ids)

    def invalidate_chunks(self, sources):
        for row in self.lib.memory.memory_log:
            if (row.get('category') == 'document_chunk'
                    and row['metadata']['source_id'] in sources):
                row['thought'] += ' inconsistent'
        self.path.write_text(json.dumps(self.lib.memory.memory_log), encoding='utf-8')

    def test_real_mixed_extraction_count_and_restart(self):
        d = self.ingestion
        ids = self.seed(18, mixed=True)
        self.invalidate_chunks(ids)
        with patch.object(self.lib, '_verify_search_source',
                          wraps=self.lib._verify_search_source) as verify, patch.object(
                self.lib, '_run_extract_worker', wraps=self.lib._run_extract_worker) as worker, patch.object(
                d, '_extract_bytes', wraps=d._extract_bytes) as text:
            started = time.monotonic()
            with self.assertRaises(d.SearchBudgetExceeded) as raised:
                self.lib.search('Meridian cobalt compass')
            elapsed = time.monotonic() - started
        self.assertEqual(raised.exception.reason, 'source_attempts')
        self.assertEqual(raised.exception.matches, [])
        self.assertEqual(verify.call_count, d.SEARCH_MAX_SOURCE_ATTEMPTS)
        self.assertEqual(worker.call_count + text.call_count, verify.call_count)
        self.assertGreater(worker.call_count, 0)
        self.assertGreater(text.call_count, 0)
        print(f'Invalid mixed corpus: {verify.call_count} attempts, {worker.call_count} workers, '
              f'{text.call_count} text extracts, {elapsed:.3f}s')
        with contextlib.redirect_stdout(io.StringIO()):
            restarted = d.DocumentLibrary(self.memory())
        with self.assertRaises(d.SearchBudgetExceeded):
            restarted.search('Meridian cobalt compass')
        self.assertEqual(restarted.search('absentword'), [])

    def test_partial_final_integrity_and_no_cross_request_cache(self):
        d = self.ingestion
        ids = self.seed(5)
        self.invalidate_chunks(ids[1:])
        with patch.object(d, 'SEARCH_MAX_SOURCE_ATTEMPTS', 2):
            for _ in range(2):
                with patch.object(self.lib, '_verify_search_source',
                                  wraps=self.lib._verify_search_source) as verify:
                    with self.assertRaises(d.SearchBudgetExceeded) as raised:
                        self.lib.search('Meridian cobalt compass')
                    self.assertEqual(verify.call_count, 2)
                    self.assertEqual([r['source_id'] for r in raised.exception.matches], ids[:1])
            original_verify = self.lib._verify_search_source
            receipt = next(r for r in self.lib.receipts() if r['source_id'] == ids[0])
            original = self.lib.root / receipt['managed_copy']
            original_bytes = original.read_bytes()
            for mutation in ('original', 'primary'):
                saved = self.path.read_bytes()

                def verify_and_mutate(receipt, *args, **kwargs):
                    result = original_verify(receipt, *args, **kwargs)
                    if result and receipt['source_id'] == ids[0]:
                        if mutation == 'original':
                            original.write_bytes(b'changed')
                        else:
                            self.path.write_bytes(saved + b' ')
                    return result

                with patch.object(self.lib, '_verify_search_source', side_effect=verify_and_mutate):
                    with self.assertRaises(d.SearchBudgetExceeded) as raised:
                        self.lib.search('Meridian cobalt compass')
                self.assertEqual(raised.exception.matches, [])
                original.write_bytes(original_bytes)
                self.path.write_bytes(saved)

    def test_healthy_formats_and_late_approved_alias(self):
        d = self.ingestion
        ids = self.seed(9, mixed=True)
        with contextlib.redirect_stdout(io.StringIO()):
            restarted = d.DocumentLibrary(self.memory())
        rows = restarted.search('Meridian cobalt compass', limit=9)
        self.assertEqual([r['source_id'] for r in rows], ids)
        self.assertEqual({r['filename'].rsplit('.', 1)[-1] for r in rows}, {'txt','pdf','docx'})
        raw = b'Synthetic customer chose opaque acrylic.'
        with contextlib.redirect_stdout(io.StringIO()):
            alias = restarted.import_bytes('decision.txt', raw, approval={
                'preview_sha256': hashlib.sha256(raw).hexdigest(),
                'links': [{'concept': '#finish_choice', 'aliases': ['coating'],
                           'state': 'selected_existing'}],
            }, approving_actor='dashboard-operator')['source_id']
        matches = restarted.search('Meridian cobalt compass coating', context_distinct=True)
        self.assertEqual(len(matches), 6)
        self.assertEqual(matches[-1]['source_id'], alias)
        self.assertTrue(matches[-1]['recall_reasons'])
        with patch.object(d, 'SEARCH_MAX_SOURCE_ATTEMPTS', 6):
            with self.assertRaises(d.SearchBudgetExceeded) as raised:
                restarted.search('Meridian cobalt compass coating', context_distinct=True)
        self.assertEqual(len(raised.exception.matches), 6)
        self.assertNotIn(alias, [r['source_id'] for r in raised.exception.matches])
        # Exactly hitting cap with no more necessary work is not exhaustion.
        with patch.object(d, 'SEARCH_MAX_SOURCE_ATTEMPTS', 6):
            self.assertEqual(len(restarted.search('Meridian cobalt compass')), 6)

    def test_elapsed_and_worker_deadline(self):
        d = self.ingestion
        self.seed(1)
        with patch.object(d, 'SEARCH_VERIFY_BUDGET_SEC', 0), patch.object(
                self.lib, '_verify_search_source', wraps=self.lib._verify_search_source) as verify:
            with self.assertRaises(d.SearchBudgetExceeded) as raised:
                self.lib.search('Meridian cobalt')
        self.assertEqual(raised.exception.reason, 'elapsed')
        self.assertEqual(verify.call_count, 0)
        # Actual subprocess call boundary: remaining request time, not the
        # ordinary >=30s per-file timeout. No output accepted from timed-out worker.
        with patch.object(d.time, 'monotonic', return_value=100), patch.object(
                d.subprocess, 'run', side_effect=subprocess.TimeoutExpired('synthetic', 0.25)) as run:
            with self.assertRaises(d.SearchBudgetExceeded) as raised:
                self.lib._run_extract_worker(self.path, '.pdf', self.path, 1,
                                             search_deadline=100.25)
        self.assertEqual(raised.exception.reason, 'elapsed')
        self.assertEqual(run.call_args.kwargs['timeout'], 0.25)
        # Ordinary import behavior is unchanged and doesn't claim search exhaustion.
        with patch.object(d.subprocess, 'run', side_effect=subprocess.TimeoutExpired('synthetic', 30)):
            with self.assertRaises(d.ImportFailure) as failure:
                self.lib._run_extract_worker(self.path, '.pdf', self.path, 1)
        self.assertNotIsInstance(failure.exception, d.SearchBudgetExceeded)

    def test_worker_timeout_reports_incomplete_search(self):
        d = self.ingestion
        self.seed(3, mixed=True)
        # Search still ranks and verifies real sources; only the parser process
        # deadline is injected. Its exhaustion must not be swallowed as a
        # generic invalid source and followed by more source attempts.
        with patch.object(d.subprocess, 'run', side_effect=subprocess.TimeoutExpired('synthetic', 1)) as worker:
            with self.assertRaises(d.SearchBudgetExceeded) as raised:
                self.lib.search('Meridian cobalt compass')
        self.assertEqual(raised.exception.reason, 'elapsed')
        self.assertEqual(worker.call_count, 1)
        self.assertTrue(all(row['filename'].endswith('.txt') for row in raised.exception.matches))

    def test_actual_api_and_chat_boundary(self):
        d = self.ingestion
        self.seed(3)
        # Compile the exact route from source, shimming only the Flask envelope.
        tree = ast.parse((ROOT / 'project_guardian/ui_control_panel.py').read_text(encoding='utf-8'))
        route = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                     and n.name == 'api_documents_search')
        route.decorator_list = []
        scope = dict(document_request_gate=lambda: None, jsonify=lambda x: x,
                     request=types.SimpleNamespace(get_json=lambda **kw: {'query': 'Meridian cobalt'}),
                     self=types.SimpleNamespace(_runtime_memory_core=lambda: self.lib.memory))
        exec(compile(ast.Module([route], type_ignores=[]), 'exact route source', 'exec'), scope)
        from project_guardian.local_memory_chat import build_context_from_adapter, ChatBoundaryError
        from project_guardian.restricted_runtime_adapter import (
            LocalPrincipal, RestrictedRuntimeAdapter, OPERATOR_FACT_PERMISSIONS,
        )
        adapter = RestrictedRuntimeAdapter(memory_filepath=str(self.path), principals=[
            LocalPrincipal('dashboard-operator', 'offline', OPERATOR_FACT_PERMISSIONS)
        ])
        with patch.object(d, 'SEARCH_MAX_SOURCE_ATTEMPTS', 1):
            result = scope['api_documents_search']()
            self.assertTrue(result['success'])
            self.assertFalse(result['complete'])
            self.assertEqual(len(result['matches']), 1)
            self.assertIn('incomplete', result['warning'])
            with self.assertRaisesRegex(ChatBoundaryError, 'incomplete'):
                build_context_from_adapter(adapter, 'Meridian cobalt', {})
        # Exercise the actual contained chat entry point. The existing 503
        # error response is displayed by the UI; no generation may occur.
        from project_guardian.conversation_continuity import ConversationStore
        from project_guardian.local_memory_chat import LocalOllama
        method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                      and n.name == '_contained_local_model_chat')
        helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                   and n.name in ('_is_loopback_addr', '_normalize_loopback_addr')]
        scope.update(ipaddress=ipaddress, Optional=Optional, Dict=Dict, Any=Any,
                     os=os, json=json, logger=logging.getLogger('offline'),
                     _LOOPBACK_HOSTS=frozenset(('127.0.0.1', 'localhost', '::1')),
                     _DASHBOARD_OPERATOR_IDENTITY='dashboard-operator',
                     request=types.SimpleNamespace(remote_addr='127.0.0.1'))
        exec(compile(ast.Module(helpers + [method], type_ignores=[]), 'exact chat source', 'exec'), scope)
        panel = types.SimpleNamespace(
            _restricted_adapter=lambda: adapter, _dashboard_operator_token=lambda: 'offline',
            _conversation_store=lambda: ConversationStore(self.path.parent / 'conversations'))
        with patch.object(d, 'SEARCH_MAX_SOURCE_ATTEMPTS', 1), patch.dict(
                os.environ, {'ELYSIA_LOCAL_MODEL': 'fixture'}), patch.object(
                LocalOllama, 'generate', side_effect=AssertionError('model must not run')) as gen:
            response, status = scope['_contained_local_model_chat'](
                panel, 'Meridian cobalt', operator_headers={'X-Elysia-Identity': 'dashboard-operator', 'X-Elysia-Token': 'offline'}, allow_calculator=False)
        self.assertEqual(status, 503)
        self.assertFalse(response['success'])
        self.assertIn('incomplete', response['error'])
        gen.assert_not_called()
        scope['request'] = types.SimpleNamespace(get_json=lambda **kw: {'query': 'Meridian cobalt'})
        result = scope['api_documents_search']()
        self.assertTrue(result['complete'])
        self.assertEqual(len(result['matches']), 3)
        self.assertTrue(build_context_from_adapter(adapter, 'Meridian cobalt', {})['evidence'])


if __name__ == '__main__':
    unittest.main()
