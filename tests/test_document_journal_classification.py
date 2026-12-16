"""Real disposable primary journal and bounded extractor, across process restarts."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RAW = b'preface ' * 180 + b'Meridian color violet. ' + b'appendix ' * 170
SOURCE = 'doc_' + hashlib.sha256(RAW).hexdigest()


def worker(store, action):
    sys.path.insert(0, str(ROOT))
    # Avoid eager Guardian startup; use actual MemoryCore and extraction worker.
    package = types.ModuleType('project_guardian')
    package.__path__ = [str(ROOT / 'project_guardian')]
    sys.modules['project_guardian'] = package
    from project_guardian.document_ingestion import DocumentLibrary, ImportFailure
    from project_guardian.memory import MemoryCore

    lib = DocumentLibrary(MemoryCore(str(store), enable_timeline_logging=False,
                                     enable_vector_search=False))
    if action == 'seed':
        lib.import_bytes('sample.txt', RAW)
        lib.import_bytes('control.txt', b'Unrelated juniper control')
        result = {'ok': True}
    elif action in ('approved', 'approved_duplicate', 'approved_retag'):
        raw = b'Synthetic customer chose an opaque acrylic.'
        approval = {'preview_sha256': hashlib.sha256(raw).hexdigest(),
                    'links': [{'concept': '#finish_choice', 'aliases': ['coating'],
                               'state': 'selected_existing'}]}
        try:
            kwargs = {} if action == 'approved_duplicate' else {
                'approval': approval, 'approving_actor': 'dashboard-operator'}
            value = lib.import_bytes('decision.txt', raw, **kwargs)
            result = {'ok': True, 'duplicate': value['duplicate'],
                      'association': value['approved_document_association_v1']}
        except ImportFailure as exc:
            result = {'ok': False, 'reason': str(exc)}
    elif action in ('interrupt', 'interrupt_partial', 'interrupt_unmarked', 'interrupt_unmarked_partial'):
        save = lib._save

        def stop(category, text, meta):
            if action in ('interrupt', 'interrupt_unmarked'):
                if category == 'document_source' and meta.get('status') == 'completed':
                    if action == 'interrupt_unmarked':
                        raise SystemExit('synthetic exit before completion receipt')
                    raise OSError('synthetic interrupted completion')
            elif category == 'document_chunk' and meta['chunk_number'] == 1:
                if action == 'interrupt_unmarked_partial':
                    raise SystemExit('synthetic exit before failure receipt')
                raise OSError('synthetic interrupted chunk write')
            return save(category, text, meta)

        lib._save = stop
        try:
            lib.import_bytes('sample.txt', RAW)
        except ImportFailure:
            result = {'ok': False, 'marked': True}
        except SystemExit:
            if action not in ('interrupt_unmarked', 'interrupt_unmarked_partial'):
                raise
            result = {'ok': False, 'marked': False}
        else:
            raise AssertionError('interrupt did not occur')
    else:
        if action.startswith('stale_'):
            # Change authoritative bytes after this MemoryCore loaded them.
            rows = json.loads(store.read_text(encoding='utf-8'))
            rows[-1]['thought'] += ' changed outside this instance'
            store.write_text(json.dumps(rows), encoding='utf-8')
            action = action.removeprefix('stale_')
        try:
            if action == 'preview':
                value = lib.preview_bytes('sample.txt', RAW)
                result = {'ok': True, 'known': value['already_imported']}
            else:
                raw = RAW.replace(b'violet', b'yellow') if action == 'new_version' else RAW
                name = 'renamed.txt' if action == 'renamed' else 'sample.txt'
                if action == 'bad_approval':
                    value = lib.import_bytes(name, raw, approval={'preview_sha256': 'bad', 'links': []},
                                             approving_actor='dashboard-operator')
                else:
                    value = lib.import_bytes(name, raw)
                result = {'ok': True, 'duplicate': value['duplicate'],
                          'source_id': value['source_id'], 'attempt': value['attempt']}
        except ImportFailure as exc:
            result = {'ok': False, 'reason': str(exc)}
    print(json.dumps(result))


class DocumentJournalTests(unittest.TestCase):
    def call(self, store, action):
        out = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()),
                              str(store), action], capture_output=True, text=True,
                             timeout=90, check=True)
        return json.loads(out.stdout.splitlines()[-1])

    def fixture(self, root):
        store = root / 'memory.json'
        store.write_text('[]', encoding='utf-8')
        return store, root / 'documents' / (SOURCE + '.txt')

    def damage(self, store, case):
        rows = json.loads(store.read_text(encoding='utf-8'))
        receipt = next(r for r in reversed(rows)
                       if r['category'] == 'document_source' and r['metadata']['source_id'] == SOURCE)
        meta = receipt['metadata']
        if case in ('category', 'category_and_thought'):
            receipt['category'] = 'general'
            if case == 'category_and_thought':
                receipt['thought'] = 'Damaged journal label'
        elif case == 'processing':
            meta['status'] = 'processing'
        elif case == 'processing_stripped':
            meta['status'] = 'processing'
            for field in ('chunk_count', 'page_count', 'char_count', 'elapsed_ms', 'completed_at'):
                meta.pop(field)
        elif case == 'failed':
            meta['status'] = 'failed'
        elif case == 'source_id':
            meta['source_id'] = 'doc_' + 'f' * 64
        elif case == 'sha256':
            meta['sha256'] = 'f' * 64
        elif case == 'managed_copy':
            meta['managed_copy'] = '../outside.txt'
        elif case == 'attempt':
            meta['attempt'] = True
        elif case == 'progress':
            meta['progress_pct'] = 99
        elif case == 'count':
            meta['chunk_count'] = True
        elif case == 'version':
            meta['processing_version'] = 'unknown'
        elif case == 'imported_timestamp':
            meta['imported_at'] = 'yesterday'
        else:
            meta['completed_at'] = {'timestamp_bool': True, 'timestamp_bad': 'yesterday',
                                    'timestamp_naive': '2026-12-15T10:00:00',
                                    'timestamp_offset': '2026-12-15T10:00:00+01:00'}[case]
        if case == 'category':
            middle = next(r for r in rows if r['category'] == 'document_chunk'
                          and r['metadata'].get('source_id') == SOURCE
                          and r['metadata']['chunk_number'] == 1)
            rows.remove(middle)
        store.write_text(json.dumps(rows), encoding='utf-8')

    def assert_refused_without_writes(self, store, original):
        before = store.read_bytes()
        source_before = original.read_bytes() if original.exists() else None
        for action in ('preview', 'renamed'):
            with self.subTest(action=action):
                result = self.call(store, action)
                self.assertFalse(result['ok'], result)
                self.assertIn('recovery needed', result['reason'])
                self.assertEqual(store.read_bytes(), before)
                self.assertEqual(original.read_bytes() if original.exists() else None,
                                 source_before)

    def test_attributable_malformed_journal_refuses_preview_and_import(self):
        for case in ('category', 'category_and_thought', 'processing', 'processing_stripped', 'failed',
                     'source_id', 'sha256', 'managed_copy', 'attempt', 'progress', 'count',
                     'version', 'imported_timestamp', 'timestamp_bool', 'timestamp_bad',
                     'timestamp_naive', 'timestamp_offset'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                store, original = self.fixture(Path(tmp))
                self.assertTrue(self.call(store, 'seed')['ok'])
                self.damage(store, case)
                self.assert_refused_without_writes(store, original)

    def test_completed_source_requires_intact_passages_and_original(self):
        for case in ('missing', 'duplicate', 'rehashed', 'position', 'boolean',
                     'foreign_id', 'extra', 'absent', 'replaced', 'wrong_count'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                store, original = self.fixture(Path(tmp))
                self.call(store, 'seed')
                rows = json.loads(store.read_text(encoding='utf-8'))
                chunks = [r for r in rows if r['category'] == 'document_chunk'
                          and r['metadata']['source_id'] == SOURCE]
                target = chunks[1]
                meta = target['metadata']
                if case == 'missing':
                    rows.remove(target)
                elif case == 'duplicate':
                    rows[rows.index(target)] = chunks[0]
                elif case == 'rehashed':
                    target['thought'] = target['thought'].replace('violet', 'orange')
                    self.assertIn('orange', target['thought'])
                    meta['content_sha256'] = hashlib.sha256(target['thought'].encode()).hexdigest()
                elif case == 'position':
                    meta['start'] += 1
                elif case == 'boolean':
                    meta['chunk_number'] = True
                elif case in ('foreign_id', 'extra'):
                    copy = json.loads(json.dumps(target))
                    copy['metadata']['source_id' if case == 'foreign_id' else 'chunk_id'] = 'other'
                    rows.append(copy)
                elif case == 'absent':
                    original.unlink()
                elif case == 'replaced':
                    original.write_bytes(RAW.replace(b'violet', b'orange'))
                else:
                    receipt = next(r['metadata'] for r in reversed(rows)
                                   if r['category'] == 'document_source'
                                   and r['metadata']['source_id'] == SOURCE)
                    receipt['chunk_count'] = receipt['chunks_written'] = 2
                store.write_text(json.dumps(rows), encoding='utf-8')
                before = store.read_bytes()
                preserved = original.read_bytes() if original.exists() else None
                for action in ('preview', 'renamed'):
                    with self.subTest(action=action):
                        result = self.call(store, action)
                        self.assertFalse(result['ok'], result)
                        self.assertIn('recovery', result['reason'])
                        self.assertEqual(store.read_bytes(), before)
                        self.assertEqual(original.read_bytes() if original.exists() else None, preserved)

    @patch.dict(sys.modules)
    def test_verified_search_rejects_tampering_and_keeps_other_hits(self):
        if 'project_guardian' not in sys.modules:
            package = types.ModuleType('project_guardian')
            package.__path__ = [str(ROOT / 'project_guardian')]
            sys.modules['project_guardian'] = package
        from project_guardian.document_ingestion import DocumentLibrary
        from project_guardian.memory import MemoryCore
        from project_guardian.local_memory_chat import build_context_from_adapter
        from project_guardian.restricted_runtime_adapter import (
            LocalPrincipal, OPERATOR_FACT_PERMISSIONS, RestrictedRuntimeAdapter,
        )
        with tempfile.TemporaryDirectory() as tmp:
            store, original = self.fixture(Path(tmp))
            self.call(store, 'seed')
            other = DocumentLibrary(MemoryCore(str(store), enable_timeline_logging=False,
                                               enable_vector_search=False))
            good = other.import_bytes('other.txt', b'Meridian control')['source_id']
            clean = store.read_bytes()
            def reopen():
                return RestrictedRuntimeAdapter(
                    principals=[LocalPrincipal('fixture', 'offline', OPERATOR_FACT_PERMISSIONS)],
                    memory_filepath=str(store))
            for mode in ('disk', 'live', 'rehashed', 'position', 'missing', 'replaced',
                         'withdrawn', 'filename', 'unrelated', 'clean'):
                with self.subTest(mode=mode):
                    store.write_bytes(clean)
                    original.write_bytes(RAW)
                    adapter = reopen()
                    library = DocumentLibrary(adapter.memory)
                    query = 'Meridian color'
                    self.assertEqual(library.search(query, limit=1)[0]['source_id'], SOURCE)
                    rows = adapter.memory.memory_log if mode == 'live' else json.loads(clean)
                    target = next(r for r in rows if r['category'] == 'document_chunk'
                                  and 'violet' in r['thought'])
                    if mode in ('disk', 'live', 'rehashed'):
                        target['thought'] = target['thought'].replace('violet', 'orange')
                        if mode == 'rehashed':
                            target['metadata']['content_sha256'] = hashlib.sha256(
                                target['thought'].encode()).hexdigest()
                    elif mode == 'filename':
                        target['metadata']['filename'] = 'other.txt'
                    elif mode == 'position':
                        target['metadata']['start'] += 1
                    elif mode == 'missing':
                        original.unlink()
                    elif mode == 'replaced':
                        original.write_bytes(RAW.replace(b'violet', b'orange'))
                    elif mode == 'withdrawn':
                        next(r for r in reversed(rows) if r['category'] == 'document_source'
                             and r['metadata']['source_id'] == SOURCE)['metadata']['status'] = 'failed'
                    elif mode == 'unrelated':
                        rows.append({'category': 'general', 'thought': 'unrelated', 'metadata': {}})
                    if mode not in ('live', 'clean'):
                        store.write_text(json.dumps(rows), encoding='utf-8')
                    before = store.read_bytes()
                    for current in (adapter, reopen()):
                        valid = mode in ('clean', 'unrelated') or (mode == 'live' and current is not adapter)
                        for distinct in (False, True):
                            hits = DocumentLibrary(current.memory).search(
                                query, limit=1, context_distinct=distinct)
                            self.assertEqual([r['source_id'] for r in hits], [SOURCE if valid else good])
                        evidence = build_context_from_adapter(current, query, {})['evidence']
                        ids = {r['source_id'] for r in evidence}
                        self.assertEqual(SOURCE in ids, valid)
                        self.assertIn(good, ids)
                        self.assertNotIn('orange', json.dumps(evidence))
                    self.assertEqual(store.read_bytes(), before)

    def test_clean_rename_new_source_and_unrelated_general_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, original = self.fixture(Path(tmp))
            self.call(store, 'seed')
            rows = json.loads(store.read_text(encoding='utf-8'))
            rows.append({'category': 'general', 'thought': 'A general reference to a document',
                         'metadata': {'source_id': SOURCE, 'sha256': SOURCE[4:], 'status': 'reading'}})
            # Corrupt another source's completion; it must not poison this source.
            other = next(r for r in reversed(rows) if r['category'] == 'document_source'
                         and r['metadata']['source_id'] != SOURCE)
            other['category'] = 'general'
            store.write_text(json.dumps(rows), encoding='utf-8')
            before = store.read_bytes()
            self.assertTrue(self.call(store, 'preview')['known'])
            self.assertTrue(self.call(store, 'renamed')['duplicate'])
            self.assertEqual(store.read_bytes(), before)
            self.assertEqual(original.read_bytes(), RAW)
            changed = self.call(store, 'new_version')
            self.assertTrue(changed['ok'])
            self.assertFalse(changed['duplicate'])
            self.assertNotEqual(changed['source_id'], SOURCE)
            self.assertFalse(self.call(store, 'bad_approval')['ok'])

    def test_genuine_partial_and_completion_save_failures_can_resume(self):
        for action in ('interrupt', 'interrupt_partial', 'interrupt_unmarked',
                       'interrupt_unmarked_partial'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                store, original = self.fixture(Path(tmp))
                interrupted = self.call(store, action)
                self.assertFalse(interrupted['ok'])
                self.assertEqual(interrupted['marked'], not action.startswith('interrupt_unmarked'))
                before = store.read_bytes()
                records = json.loads(before)
                latest = next(r['metadata'] for r in reversed(records)
                              if r['category'] == 'document_source')
                self.assertEqual(latest['status'],
                                 'failed' if interrupted['marked'] else 'processing')
                preview = self.call(store, 'preview')
                self.assertTrue(preview['ok'], preview)
                self.assertFalse(preview['known'])
                self.assertEqual(store.read_bytes(), before)
                retry = self.call(store, 'renamed')
                self.assertTrue(retry['ok'], retry)
                self.assertFalse(retry['duplicate'])
                self.assertEqual(retry['attempt'], 2)
                self.assertTrue(self.call(store, 'renamed')['duplicate'])
                self.assertEqual(original.read_bytes(), RAW)
                rows = json.loads(store.read_text(encoding='utf-8'))
                self.assertEqual(sum(r['category'] == 'document_chunk' for r in rows), 3)

    def test_attempt_continuity_refuses_counter_rollback_after_three_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, original = self.fixture(Path(tmp))
            for _ in range(3):
                self.assertFalse(self.call(store, 'interrupt_partial')['ok'])
            before = store.read_bytes()
            rows = json.loads(before)
            self.assertEqual([r['metadata']['attempt'] for r in rows
                              if r['category'] == 'document_source'], [1, 1, 2, 2, 3, 3])
            self.assertFalse(self.call(store, 'preview')['known'])
            exhausted = self.call(store, 'renamed')
            self.assertFalse(exhausted['ok'], exhausted)
            self.assertIn('3 attempts', exhausted['reason'])
            self.assertEqual(store.read_bytes(), before)
            self.assertEqual(original.read_bytes(), RAW)
            rows[-1]['metadata']['attempt'] = 2
            store.write_text(json.dumps(rows), encoding='utf-8')
            self.assert_refused_without_writes(store, original)

    def test_attempt_continuity_refuses_out_of_sequence_rows(self):
        for case in ('completion', 'progress', 'first_start', 'missing_start',
                     'duplicate_start'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                store, original = self.fixture(Path(tmp))
                self.call(store, 'seed')
                rows = json.loads(store.read_bytes())
                journal = [r for r in rows if r['category'] == 'document_source'
                           and r['metadata']['source_id'] == SOURCE]
                self.assertEqual([r['metadata']['attempt'] for r in journal], [1, 1, 1])
                if case == 'missing_start':
                    rows.remove(journal[0])
                elif case == 'duplicate_start':
                    rows.insert(rows.index(journal[0])+1, journal[0].copy())
                else:
                    index = {'first_start': 0, 'progress': 1, 'completion': 2}[case]
                    journal[index]['metadata']['attempt'] = 2
                store.write_text(json.dumps(rows), encoding='utf-8')
                self.assert_refused_without_writes(store, original)

    def test_approved_completion_and_no_retag_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, _ = self.fixture(Path(tmp))
            approved = self.call(store, 'approved')
            self.assertTrue(approved['ok'], approved)
            self.assertEqual(approved['association']['approving_actor'], 'dashboard-operator')
            before = store.read_bytes()
            duplicate = self.call(store, 'approved_duplicate')
            self.assertTrue(duplicate['ok'], duplicate)
            self.assertTrue(duplicate['duplicate'])
            self.assertEqual(duplicate['association'], approved['association'])
            self.assertFalse(self.call(store, 'approved_retag')['ok'])
            self.assertEqual(store.read_bytes(), before)

    def test_unavailable_primary_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, original = self.fixture(Path(tmp))
            self.call(store, 'seed')
            store.write_bytes(b'{not JSON')
            self.assert_refused_without_writes(store, original)

    def test_stale_loaded_primary_fails_closed(self):
        for action in ('stale_preview', 'stale_renamed'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                store, original = self.fixture(Path(tmp))
                self.call(store, 'seed')
                result = self.call(store, action)
                self.assertFalse(result['ok'], result)
                self.assertIn('recovery needed', result['reason'])
                self.assertEqual(original.read_bytes(), RAW)
                self.assertTrue(json.loads(store.read_text())[-1]['thought']
                                .endswith('changed outside this instance'))


if __name__ == '__main__':
    if len(sys.argv) == 3:
        worker(Path(sys.argv[1]), sys.argv[2])
    else:
        unittest.main()
