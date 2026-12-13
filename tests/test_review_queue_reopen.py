import json
import pytest
from project_guardian.review_queue import ReviewQueue

@pytest.mark.parametrize('status', ['approved', 'denied'])
def test_reopen(tmp_path, status):
    q = ReviewQueue(tmp_path / 'queue.jsonl')
    a = q.enqueue('test', 'read', {})
    b = q.enqueue('test', 'read', {})
    assert q.update_status(a, status, 'human', 'test')
    before = q.queue_file.read_bytes()
    q = ReviewQueue(q.queue_file)
    assert q.get_request(a).status == status
    assert [r.request_id for r in q.list_pending()] == [b]
    assert not q.update_status(a, status)
    assert not q.update_status(a, 'denied' if status == 'approved' else 'approved')
    assert q.queue_file.read_bytes() == before

@pytest.mark.parametrize('bad', [[], None, {}, {'request_id': []}, {'request_id': ''}, {'request_id': '   '}])
def test_malformed(tmp_path, bad):
    q = ReviewQueue(tmp_path / 'queue.jsonl')
    a = q.enqueue('test', 'read', {})
    with q.queue_file.open('a') as f:
        f.write('broken json\n' + json.dumps(bad) + '\n')
    b = q.enqueue('test', 'read', {})
    before = q.queue_file.read_bytes()
    assert [r.request_id for r in q.list_pending()] == [a,b]
    assert q.get_request(b).request_id == b
    assert q.queue_file.read_bytes() == before

@pytest.mark.parametrize('status', ['pending', 'invalid', None, []])
def test_invalid_transition(tmp_path, status):
    q = ReviewQueue(tmp_path / 'queue.jsonl')
    a = q.enqueue('test', 'read', {})
    before = q.queue_file.read_bytes()
    assert not q.update_status(a, status)
    assert q.queue_file.read_bytes() == before

@pytest.mark.parametrize('row', [{'status':'denied'}, {'status':'approved','context':None}, {'status':'invalid'}])
def test_ambiguous_row_fences_id(tmp_path, row):
    q = ReviewQueue(tmp_path / 'queue.jsonl')
    a = q.enqueue('test','read',{})
    pending = q.get_request(a).to_dict()
    if 'context' in row:
        row = {**pending, **row}
    with q.queue_file.open('a') as f:
        f.write(json.dumps({**row, 'request_id':a})+'\n')
        f.write(json.dumps(pending)+'\n')
    b = q.enqueue('test','read',{})
    before = q.queue_file.read_bytes()
    assert q.get_request(a) is None
    assert [r.request_id for r in q.list_pending()] == [b]
    assert not q.update_status(a,'approved')
    assert q.queue_file.read_bytes() == before

def test_terminal_never_reopened_by_history(tmp_path):
    q = ReviewQueue(tmp_path / 'queue.jsonl')
    a = q.enqueue('test','read',{})
    pending = q.get_request(a).to_dict()
    assert q.update_status(a,'denied')
    with q.queue_file.open('a') as f:
        f.write(json.dumps(pending)+'\n')
    assert q.get_request(a).status == 'denied'
    assert not q.list_pending()
