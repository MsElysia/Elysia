"""Real interrupted ordinary imports must not complete with unverified passages."""
import copy
import hashlib
import io
import json
from pathlib import Path

import pytest

from project_guardian.document_ingestion import DocumentLibrary, ImportFailure, VERSION, _extract_bytes
from project_guardian.local_memory_chat import build_context_from_adapter
from test_control_panel_restricted_runtime import _auth, _memory, _panel

RAW = (b'Veridia cobalt compass location Lumenport observatory. ' * 65
       + b'Final marker cerulean.' )
SOURCE = 'doc_' + hashlib.sha256(RAW).hexdigest()
CONTROL = b'Unrelated juniper lighthouse stores a bronze sextant.'
OTHER = 'doc_' + hashlib.sha256(CONTROL).hexdigest()
PRIVATE = 'PRIVATE_SYNTHETIC_DAMAGED_PASSAGE'


def opened(path):
    return DocumentLibrary(_memory(path))


def disk(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, rows):
    path.write_text(json.dumps(rows), encoding='utf-8')


def chunks(rows, source=SOURCE):
    return [r for r in rows if r['category'] == 'document_chunk'
            and (r['metadata'].get('source_id') == source
                 or str(r['metadata'].get('chunk_id')).startswith(source + ':'))]


def journal(rows, source=SOURCE):
    return [r for r in rows if r['category'] == 'document_source'
            and r['metadata']['source_id'] == source]


def interrupt(lib, raw=RAW, name='original.txt', *, marked, full=False):
    original = lib._save

    def stop(category, thought, meta):
        boundary = (category == 'document_source' and meta['status'] == 'completed'
                    if full else category == 'document_chunk' and meta['chunk_number'] == 1)
        if boundary:
            if marked:
                raise OSError('synthetic interrupted write')
            raise SystemExit('synthetic interrupted process')
        return original(category, thought, meta)

    lib._save = stop
    try:
        with pytest.raises(ImportFailure if marked else SystemExit):
            lib.import_bytes(name, raw)
    finally:
        lib._save = original


def seeded(path, marked):
    lib = opened(path)
    lib.import_bytes('control.txt', CONTROL)
    interrupt(lib, marked=marked)
    rows = disk(path)
    assert len(chunks(rows)) == 1
    assert journal(rows)[-1]['metadata']['status'] == ('failed' if marked else 'processing')
    assert lib.root.joinpath(SOURCE + '.txt').read_bytes() == RAW
    return rows


def damage(rows, case):
    r = chunks(rows)[0]
    m = r['metadata']
    if case in ('thought', 'rehashed'):
        r['thought'] = PRIVATE
        if case == 'rehashed':
            m['content_sha256'] = hashlib.sha256(r['thought'].encode()).hexdigest()
    elif case == 'hash':
        m['content_sha256'] = '0' * 64
    elif case == 'duplicate':
        rows.append(copy.deepcopy(r))
    elif case == 'wrong-owner':
        m['source_id'] = 'doc_' + 'f' * 64
    elif case == 'extra':
        extra = copy.deepcopy(r)
        extra['metadata']['chunk_id'] = f'{SOURCE}:{VERSION}:999'
        extra['metadata']['chunk_number'] = 999
        rows.append(extra)
    elif case == 'position':
        m['start'] += 1
    elif case == 'type':
        m['chunk_number'] = False  # compares equal to 0 but wrong type
    elif case == 'trust':
        m['trust'] = 'operator'
    elif case == 'filename':
        m['filename'] = 'foreign.txt'
    elif case == 'version':
        m['processing_version'] = 'fictional-old'
    else:
        raise AssertionError(case)


def no_completion(path):
    rows = disk(path)
    assert not any(r['metadata']['status'] == 'completed' for r in journal(rows))
    fresh = opened(path)
    assert not any(r['source_id'] == SOURCE and r['status'] == 'completed' for r in fresh.receipts())
    assert all(r['source_id'] != SOURCE for r in fresh.search('Veridia cobalt compass'))
    assert any(r['source_id'] == OTHER for r in fresh.search('juniper lighthouse'))
    return rows


@pytest.mark.parametrize('marked', [True, False], ids=['failed', 'processing'])
@pytest.mark.parametrize('case', ['thought', 'rehashed', 'hash', 'duplicate', 'wrong-owner',
                                 'extra', 'position', 'type', 'trust', 'filename', 'version'])
def test_damaged_partial_retry_refused_without_rewriting(tmp_path, marked, case):
    path = tmp_path / 'memory.json'
    rows = seeded(path, marked)
    damage(rows, case)
    write(path, rows)
    before = copy.deepcopy(rows)
    lib = opened(path)
    try:
        result = lib.import_bytes('renamed.txt', RAW)
    except ImportFailure as exc:
        assert PRIVATE not in str(exc)
        result = None
    if result is not None:
        # Reproduce false completion: actual duplicate and source-specific search
        # refuse this purported successful import on the same durable generation.
        assert result['status'] == 'completed' and result['duplicate'] is False
        with pytest.raises(ImportFailure):
            opened(path).import_bytes('renamed.txt', RAW)
        assert all(r['source_id'] != SOURCE for r in opened(path).search('Veridia cobalt compass'))
    assert result is None, 'retry reported completed for damaged preserved passages'
    after = no_completion(path)
    assert after[:len(before)] == before
    assert lib.root.joinpath(SOURCE + '.txt').read_bytes() == RAW
    assert lib.root.joinpath(OTHER + '.txt').read_bytes() == CONTROL


@pytest.mark.parametrize('marked', [True, False])
@pytest.mark.parametrize('case', ['rehashed', 'wrong-owner', 'extra', 'duplicate'])
def test_authenticated_upload_retry_reports_failure(tmp_path, marked, case):
    path = tmp_path / 'memory.json'
    rows = seeded(path, marked)
    damage(rows, case)
    write(path, rows)
    panel = _panel(_memory(path), config={'contained_startup': True})
    response = panel.app.test_client().post('/api/documents', headers=_auth(panel),
                        data={'file': (io.BytesIO(RAW), 'renamed.txt')})
    body = response.get_json()
    assert response.status_code >= 400 and body['success'] is False, (response.status_code, body)
    assert PRIVATE not in response.get_data(as_text=True)
    assert no_completion(path)[:len(rows)] == rows


@pytest.mark.parametrize('marked', [True, False])
@pytest.mark.parametrize('full', [False, True])
@pytest.mark.parametrize('extension', ['.txt', '.csv'])
def test_healthy_partial_or_full_retry_rename_reopen_chat(tmp_path, marked, full, extension):
    path = tmp_path / 'memory.json'
    lib = opened(path)
    lib.import_bytes('control.txt', CONTROL)
    raw = RAW if extension == '.txt' else b'item,location\n' + RAW.replace(b' ', b',', 1)
    source = 'doc_' + hashlib.sha256(raw).hexdigest()
    interrupt(lib, raw, 'original' + extension, marked=marked, full=full)
    before = disk(path)
    kept = chunks(before, source)
    fresh = opened(path)
    receipt = fresh.import_bytes('renamed' + extension, raw)
    assert receipt['status'] == 'completed' and not receipt['duplicate']
    after = disk(path)
    assert after[:len(before)] == before
    saved = chunks(after, source)
    assert len(saved) == receipt['chunk_count'] == len(_extract_bytes(raw, None, extension, source)['chunks'])
    assert len({r['metadata']['chunk_id'] for r in saved}) == len(saved)
    assert saved[:len(kept)] == kept
    reopened = opened(path)
    assert reopened.import_bytes('third' + extension, raw)['duplicate']
    assert disk(path) == after
    assert len(list(reopened.root.glob(source + '*'))) == 1
    assert (reopened.root / receipt['managed_copy']).read_bytes() == raw
    assert any(r['source_id'] == source for r in reopened.search('Veridia cobalt compass'))
    assert any(r['source_id'] == OTHER for r in reopened.search('juniper lighthouse'))
    panel = _panel(reopened.memory, config={'contained_startup': True})
    bundle = build_context_from_adapter(panel._restricted_adapter(), 'Where is Veridia cobalt compass?', {})
    assert any(r['source_id'] == source and r['trust'] == 'untrusted_document' for r in bundle['evidence'])


@pytest.mark.parametrize('extension', ['.txt', '.csv'])
def test_healthy_new_small_source(tmp_path, extension):
    path = tmp_path / 'memory.json'
    lib = opened(path)
    raw = b'Synthetic lantern,blue'
    r = lib.import_bytes('small' + extension, raw)
    assert r['status'] == 'completed' and r['chunk_count'] == 1
    assert opened(path).import_bytes('other' + extension, raw)['duplicate']


@pytest.mark.parametrize('case', ['exact', 'wrong-owner', 'extra'])
def test_new_source_orphan_not_adopted(tmp_path, case):
    path = tmp_path / 'memory.json'
    rows = seeded(path, True)
    # A source passage without any attributable source journal is not a retry.
    rows = [r for r in rows if r not in journal(rows)]
    if case != 'exact':
        damage(rows, case)
    write(path, rows)
    before = path.read_bytes()
    lib = opened(path)
    with pytest.raises(ImportFailure):
        lib.import_bytes('original.txt', RAW)
    assert path.read_bytes() == before
    assert (lib.root / (SOURCE + '.txt')).read_bytes() == RAW
    no_completion(path)


@pytest.mark.parametrize('case', ['original', 'stale-generation', 'durable-content'])
def test_precompletion_observation_boundary(tmp_path, monkeypatch, case):
    path = tmp_path / 'memory.json'
    lib = opened(path)
    lib.import_bytes('control.txt', CONTROL)
    save = lib._save
    changed = {}
    def boundary(category, text, meta):
        save(category, text, meta)
        if category != 'document_source' or not text.startswith('Indexing progress 100%'):
            return
        if case == 'original':
            (lib.root / (SOURCE + '.txt')).write_bytes(b'changed fictional original')
        elif case == 'stale-generation':
            peer = _memory(path)
            peer.remember('Synthetic intervening peer generation', priority=0.9)
        else:
            # Genuine external corrupt bytes; stale writer must not overwrite.
            rows = disk(path)
            damage(rows, 'rehashed')
            write(path, rows)
        changed['primary'] = path.read_bytes()
    monkeypatch.setattr(lib, '_save', boundary)
    with pytest.raises(ImportFailure):
        lib.import_bytes('original.txt', RAW)
    assert changed
    if case != 'original':
        assert path.read_bytes() == changed['primary']
    else:
        assert (lib.root / (SOURCE + '.txt')).read_bytes() == b'changed fictional original'
    no_completion(path)


def test_precompletion_same_generation_duplicate_passage(tmp_path, monkeypatch):
    path = tmp_path / 'memory.json'
    lib = opened(path)
    lib.import_bytes('control.txt', CONTROL)
    save = lib._save
    observed = {}
    def boundary(category, text, meta):
        save(category, text, meta)
        if category == 'document_source' and text.startswith('Indexing progress 100%'):
            # The MemoryCore legitimately commits this additional fictional row;
            # the latest generation agrees with memory_log, but not extraction.
            row = chunks(disk(path))[0]
            lib.memory.remember(row['thought'], category='document_chunk',
                                priority=0.8, metadata=row['metadata'])
            observed['rows'] = disk(path)
    monkeypatch.setattr(lib, '_save', boundary)
    with pytest.raises(ImportFailure):
        lib.import_bytes('original.txt', RAW)
    assert observed
    assert no_completion(path)[:len(observed['rows'])] == observed['rows']


def test_wrong_owner_claims_another_real_source_without_rewriting_it(tmp_path):
    path = tmp_path / 'memory.json'
    rows = seeded(path, True)
    # Keep a truly independent third document. A corrupted foreign claim makes
    # both claimed sources fail existing search verification, not the third.
    lib = opened(path)
    third = lib.import_bytes('third.txt', b'Independent turquoise telescope.')
    rows = disk(path)
    chunks(rows)[0]['metadata']['source_id'] = OTHER
    write(path, rows)
    fresh = opened(path)
    with pytest.raises(ImportFailure):
        fresh.import_bytes('renamed.txt', RAW)
    after = disk(path)
    assert after[:len(rows)] == rows
    assert not any(r['metadata']['status'] == 'completed' for r in journal(after))
    reopened = opened(path)
    assert all(r['source_id'] not in {SOURCE, OTHER}
               for r in reopened.search('Veridia cobalt compass juniper lighthouse'))
    assert any(r['source_id'] == third['source_id'] for r in reopened.search('turquoise telescope'))
    assert (reopened.root / (OTHER + '.txt')).read_bytes() == CONTROL
