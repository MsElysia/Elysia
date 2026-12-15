"""Receipt integrity across real MemoryCore/DocumentLibrary process restarts."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
RAW = b'preface ' * 180 + b'Meridian color violet. ' + b'appendix ' * 170
SOURCE = 'doc_' + hashlib.sha256(RAW).hexdigest()


def worker(store, action):
    # Avoid eager Guardian initialization. Real primary persistence and bounded
    # extraction worker still run; no model or external service.
    sys.path.insert(0, str(ROOT))
    package = types.ModuleType('project_guardian')
    package.__path__ = [str(ROOT / 'project_guardian')]
    sys.modules['project_guardian'] = package
    from project_guardian.document_ingestion import DocumentLibrary, ImportFailure
    from project_guardian.memory import MemoryCore
    lib = DocumentLibrary(MemoryCore(str(store), enable_timeline_logging=False,
                                     enable_vector_search=False))
    started = time.perf_counter()
    if action == 'seed':
        lib.import_bytes('sample.txt', RAW)
        lib.import_bytes('control.txt', b'Unrelated juniper control')
        result = {'ok': True}
    elif action in ('interrupt', 'interrupt_partial'):
        save = lib._save
        def stop(category, text, meta):
            if action == 'interrupt':
                if category == 'document_source' and meta.get('status') == 'completed':
                    raise OSError('synthetic interrupted completion')
            elif category == 'document_chunk' and meta['chunk_number'] == 1:
                raise OSError('synthetic interrupted chunk write')
            return save(category, text, meta)
        lib._save = stop
        try:
            lib.import_bytes('sample.txt', RAW)
        except ImportFailure:
            result = {'ok': False}
        else:
            raise AssertionError('interruption did not occur')
    else:
        try:
            if action == 'preview':
                value = lib.preview_bytes('sample.txt', RAW)
                result = {'ok': True, 'known': value['already_imported']}
            else:
                raw = RAW.replace(b'violet', b'yellow') if action == 'new_version' else RAW
                name = 'renamed.txt' if action == 'renamed' else 'sample.txt'
                value = lib.import_bytes(name, raw)
                result = {'ok': True, 'duplicate': value['duplicate'],
                          'source_id': value['source_id'], 'attempt': value['attempt']}
        except ImportFailure as exc:
            result = {'ok': False, 'reason': str(exc)}
    result['elapsed_ms'] = round((time.perf_counter() - started) * 1000, 2)
    print(json.dumps(result))


class ReceiptIntegrityTests(unittest.TestCase):
    def call(self, store, action):
        out = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()),
                              str(store), action], capture_output=True, text=True,
                             timeout=90, check=True)
        return json.loads(out.stdout.splitlines()[-1])

    def fixture(self, root):
        store = root / 'memory.json'
        store.write_text('[]', encoding='utf-8')
        return store, root / 'documents' / (SOURCE + '.txt')

    def mutate(self, store, original, case):
        records = json.loads(store.read_text(encoding='utf-8'))
        chunks = [r for r in records if r.get('category') == 'document_chunk'
                  and r['metadata']['source_id'] == SOURCE]
        first, middle, _ = sorted(chunks, key=lambda r: r['metadata']['chunk_number'])
        self.assertIn('Meridian', middle['thought'])
        if case == 'missing':
            records.remove(middle)
        elif case == 'repeat':
            records[records.index(middle)] = first
        elif case in ('changed', 'rehashed'):
            middle['thought'] = middle['thought'].replace('violet', 'orange')
            if case == 'rehashed':
                middle['metadata']['content_sha256'] = hashlib.sha256(
                    middle['thought'].encode()).hexdigest()
        elif case in ('trust', 'page', 'start', 'chunk_number', 'processing_version', 'source_id'):
            middle['metadata'][case] = {
                'trust': 'trusted', 'page': 2, 'start': 1, 'chunk_number': True,
                'processing_version': 'other', 'source_id': 'doc_' + 'f' * 64,
            }[case]
        elif case == 'extra':
            extra = json.loads(json.dumps(middle))
            extra['metadata']['chunk_id'] = SOURCE + ':document-v1:9999'
            records.append(extra)
        elif case in ('receipt_processing', 'receipt_processing_stripped',
                      'receipt_failed', 'receipt_completed_bool',
                      'receipt_completed_bad_timestamp', 'receipt_completed_naive',
                      'receipt_completed_non_utc', 'failed_completion_missing'):
            receipt = next(r['metadata'] for r in reversed(records)
                           if r.get('category') == 'document_source'
                           and r['metadata']['source_id'] == SOURCE)
            if case in ('receipt_processing', 'receipt_processing_stripped'):
                receipt['status'] = 'processing'
                if case == 'receipt_processing_stripped':
                    for key in ('chunk_count', 'page_count', 'char_count',
                                'elapsed_ms', 'completed_at'):
                        receipt.pop(key)
                records.remove(middle)
            elif case == 'receipt_failed':
                receipt['status'] = 'failed'
                records.remove(middle)
            elif case == 'failed_completion_missing':
                self.assertEqual(receipt['status'], 'failed')
                self.assertIn('completed_at', receipt)
                records.remove(middle)
            else:
                receipt['completed_at'] = {
                    'receipt_completed_bool': True,
                    'receipt_completed_bad_timestamp': 'yesterday',
                    'receipt_completed_naive': '2026-12-15T10:00:00',
                    'receipt_completed_non_utc': '2026-12-15T10:00:00+01:00',
                }[case]
        elif case == 'receipt_version':
            next(r['metadata'] for r in reversed(records)
                 if r.get('category') == 'document_source'
                 and r['metadata']['source_id'] == SOURCE)['processing_version'] = 'other'
        elif case == 'receipt_path':
            next(r['metadata'] for r in reversed(records)
                 if r.get('category') == 'document_source'
                 and r['metadata']['source_id'] == SOURCE)['managed_copy'] = '../outside.txt'
        elif case == 'no_original':
            original.unlink()
        elif case == 'wrong_original':
            original.write_bytes(b'not the original')
        store.write_text(json.dumps(records), encoding='utf-8')

    def test_completed_damage_refuses_preview_and_duplicate_without_writes(self):
        for case in ('missing', 'repeat', 'changed', 'rehashed', 'trust', 'page', 'start',
                     'chunk_number', 'processing_version', 'source_id', 'extra',
                     'receipt_version', 'receipt_path', 'no_original', 'wrong_original',
                     'receipt_processing', 'receipt_processing_stripped',
                     'receipt_failed', 'receipt_completed_bool',
                     'receipt_completed_bad_timestamp', 'receipt_completed_naive',
                     'receipt_completed_non_utc'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                store, original = self.fixture(Path(tmp))
                self.assertTrue(self.call(store, 'seed')['ok'])
                self.mutate(store, original, case)
                before = store.read_bytes()
                source_before = original.read_bytes() if original.exists() else None
                for action in ('preview', 'renamed'):
                    with self.subTest(action=action):
                        result = self.call(store, action)
                        self.assertFalse(result['ok'], (case, action, result))
                        self.assertIn('recovery needed', result['reason'])
                        self.assertEqual(store.read_bytes(), before)
                        self.assertEqual(original.read_bytes() if original.exists() else None,
                                         source_before)
                        if case == 'no_original':
                            self.assertIn('unavailable', result['reason'])

    def test_clean_rename_new_bytes_and_interrupted_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, original = self.fixture(Path(tmp))
            self.call(store, 'seed')
            before = store.read_bytes()
            self.assertTrue(self.call(store, 'preview')['known'])
            self.assertTrue(self.call(store, 'renamed')['duplicate'])
            self.assertEqual(store.read_bytes(), before)
            self.assertEqual(original.read_bytes(), RAW)
            changed = self.call(store, 'new_version')
            self.assertTrue(changed['ok'])
            self.assertFalse(changed['duplicate'])
            self.assertNotEqual(changed['source_id'], SOURCE)
        with tempfile.TemporaryDirectory() as tmp:
            store, original = self.fixture(Path(tmp))
            self.assertFalse(self.call(store, 'interrupt')['ok'])
            before = store.read_bytes()
            preview = self.call(store, 'preview')
            self.assertTrue(preview['ok'], preview)
            self.assertFalse(preview['known'])
            self.assertEqual(store.read_bytes(), before)
            retry = self.call(store, 'renamed')
            self.assertTrue(retry['ok'])
            self.assertFalse(retry['duplicate'])
            self.assertEqual(retry['attempt'], 2)
            self.assertTrue(self.call(store, 'renamed')['duplicate'])
            rows = json.loads(store.read_text(encoding='utf-8'))
            chunks = [r for r in rows if r['category'] == 'document_chunk']
            self.assertEqual(len(chunks), 3)
            self.assertTrue(all(r['metadata']['filename'] == 'sample.txt' for r in chunks))

    def test_failed_completion_missing_chunk_refuses_retry_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, original = self.fixture(Path(tmp))
            self.assertFalse(self.call(store, 'interrupt')['ok'])
            self.mutate(store, original, 'failed_completion_missing')
            before = store.read_bytes()
            for action in ('preview', 'renamed'):
                with self.subTest(action=action):
                    result = self.call(store, action)
                    self.assertFalse(result['ok'], result)
                    self.assertIn('recovery needed', result['reason'])
                    self.assertEqual(store.read_bytes(), before)
                    self.assertEqual(original.read_bytes(), RAW)

    def test_partial_chunk_failure_remains_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, original = self.fixture(Path(tmp))
            self.assertFalse(self.call(store, 'interrupt_partial')['ok'])
            records = json.loads(store.read_text(encoding='utf-8'))
            self.assertEqual(sum(r['category'] == 'document_chunk' for r in records), 1)
            receipt = next(r['metadata'] for r in reversed(records)
                           if r['category'] == 'document_source')
            self.assertEqual(receipt['status'], 'failed')
            self.assertNotIn('completed_at', receipt)
            before = store.read_bytes()
            preview = self.call(store, 'preview')
            self.assertTrue(preview['ok'], preview)
            self.assertFalse(preview['known'])
            self.assertEqual(store.read_bytes(), before)
            result = self.call(store, 'renamed')
            self.assertTrue(result['ok'], result)
            self.assertFalse(result['duplicate'])
            self.assertEqual(result['attempt'], 2)
            rows = json.loads(store.read_text(encoding='utf-8'))
            chunks = [r for r in rows if r['category'] == 'document_chunk']
            self.assertEqual(len(chunks), 3)
            self.assertTrue(all(r['metadata']['filename'] == 'sample.txt' for r in chunks))
            self.assertTrue(self.call(store, 'renamed')['duplicate'])

    def test_corrupt_interrupted_retry_cannot_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, original = self.fixture(Path(tmp))
            self.assertFalse(self.call(store, 'interrupt')['ok'])
            self.mutate(store, original, 'rehashed')
            before_bytes = store.read_bytes()
            before = json.loads(before_bytes)
            result = self.call(store, 'renamed')
            self.assertFalse(result['ok'], result)
            self.assertIn('recovery needed', result['reason'])
            self.assertEqual(store.read_bytes(), before_bytes)
            after = json.loads(store.read_text(encoding='utf-8'))
            self.assertEqual([r for r in before if r['category'] == 'document_chunk'],
                             [r for r in after if r['category'] == 'document_chunk'])
            self.assertFalse(any(r['category'] == 'document_source'
                                 and r['metadata']['status'] == 'completed' for r in after))


if __name__ == '__main__':
    if len(sys.argv) == 3:
        worker(Path(sys.argv[1]), sys.argv[2])
    else:
        unittest.main()
