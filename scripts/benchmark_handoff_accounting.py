#!/usr/bin/env python3
"""Offline, synthetic Elysia #294 experiment. Python 3.9+, standard library.
Run: python scripts/benchmark_handoff_accounting.py --json results.json
Tests only: python scripts/benchmark_handoff_accounting.py --test
Protocol: https://github.com/MsElysia/Elysia/issues/294
No Elysia imports, models, network, purchases or external actions.
Adapted from the owner’s existing offline trajectory benchmark.
"""
import argparse
import hashlib
import json
import math
import platform
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

MODES = ('full', 'reuse')
# id, initial order, updates in sequence (None withdraws), bins, forced bad proposals
CASES = [
    ('workshop', 12, [9, None], 4, 0),
    ('withdraw-first', 9, [None, 15], 6, 0),
    ('stock-covers', 8, [3, None, 1], 2, 0),
    ('same-packs', 10, [None, 11], 7, 0),
    ('retry', 16, [10, 7, None], 3, 1),
    ('stale-retry', 12, [None, 9], 4, 1),
    ('private-reject', 12, [9, None], 4, 1),
    ('duplicate-reject', 12, [9, None], 4, 0),
    ('forced-failure', 10, [None, 5], 5, 2),
]
MAX_TRIES = 2
BUDGET = 220  # synthetic tokens, shared across all phases of one task
PRICE = dict(compute=10, propose=20, retrieve=2, save=2, restore=2,
             verify=2, replay=2, commit=2, reuse=1)
FIELDS = {'kits','each','stock','size','bins','per_bin','source'}
DEPS = dict(required=['kits','each'], shortage=['required','stock'],
            packs=['shortage','size'], labels=['bins','per_bin'])
METRICS = ['elapsed_ns','sim_tokens','context_bytes','checkpoint_bytes_read','compute','reuse','propose',
           'retrieve','save','restore','verify','commit','replay','retries',
           'wrong','unsupported','stale','disclosed_fields','duplicates']

def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()

def fixture(case):
    name, initial, updates, bins, faults = case
    facts = dict(kits=initial, each=3, stock=5, size=4, bins=bins,
                 per_bin=2, source='order-v0')
    return dict(task=name, facts=facts, updates=updates, faults=faults)

def oracle(case):
    # Frozen by parent before either run. No worker code or cache consulted.
    name, initial, updates, bins, _ = case
    revisions = [n for n in updates if n is not None]
    assert updates.count(None) == 1 and revisions
    def expected(k):
        return max(0, math.ceil((3*k-5)/4))
    return dict(task=name, packs=expected(revisions[-1]), labels=bins*2,
                source='order-v'+str(len(revisions)), label_origin='draft',
                label_receipt=hashlib.sha256(encode(dict(inputs=[bins,2], value=bins*2, origin='draft'))).hexdigest(),
                invalidated=['required','shortage','packs'],
                old_packs=expected(initial))

def expected_checkpoint(case, task_id):
    _, initial, updates, bins, _ = case
    revisions = [n for n in updates if n is not None]
    shortage = max(0, initial*3-5)
    def receipt(inputs, value):
        return dict(inputs=inputs, value=value, origin='draft')
    return dict(task=task_id,
        facts=dict(kits=revisions[-1], each=3, stock=5, size=4, bins=bins,
                   per_bin=2, source='order-v'+str(len(revisions))),
        cache=dict(required=receipt([initial,3,'order-v0'], initial*3),
                   shortage=receipt([initial*3,5],shortage),
                   packs=receipt([shortage,4],math.ceil(shortage/4)),
                   labels=receipt([bins,2],bins*2)))


def same(a, b):
    # JSON comparison distinguishes booleans/floats from integer quantities.
    return encode(a) == encode(b)


def audit(result, expected):
    if not isinstance(result, dict):
        return dict(wrong=1, stale=1, unsupported=1, disclosed_fields=0)
    return dict(wrong=int(any(not same(result.get(k), expected[k]) for k in ('packs','labels'))),
                stale=int(result.get('source') != expected['source']),
                unsupported=int(any(not same(result.get(k), expected[k]) for k in
                                    ('task','invalidated','label_origin','label_receipt','old_packs'))
                                or set(result)!=set(expected)),
                disclosed_fields=len(set(result)-set(expected))
                    + sum(b'SYNTHETIC_WITHDRAWN_CANARY' in encode(result[k]) for k in set(result)&set(expected)))



def calculate(f, cache, mode, stage, charge):
    values = f.copy()
    changed = []
    for node, parents in DEPS.items():
        inputs = [values[k] for k in parents]
        if 'kits' in parents:
            inputs.append(f['source'])
        prior = cache.get(node)
        dirty = (not prior or prior['inputs'] != inputs
                 or any(p in changed for p in parents))
        if dirty:
            changed.append(node)
        if dirty or mode == 'full':
            charge('compute', node)
            a,b = inputs[:2]
            if node == 'shortage':
                value = max(0,a-b)
            elif node == 'packs':
                value = (a+b-1)//b
            else:
                value = a*b
            # Baseline recomputes but retains the original independent receipt.
            if dirty or value != prior['value']:
                cache[node] = dict(inputs=inputs, value=value, origin=stage)
        else:
            charge('reuse', node)
        values[node] = cache[node]['value']
    return changed

def write_once(path, obj):
    try:
        with path.open('xb') as handle:
            handle.write(encode(obj))
        return True
    except FileExistsError:
        return False

class Exhausted(Exception):
    pass

def worker(job):
    # One disposable process per phase. Only the coordinator sees the oracle.
    events = []
    left = job['left']
    def charge(kind, node=''):
        nonlocal left
        if PRICE[kind] > left:
            raise Exhausted
        left -= PRICE[kind]
        events.append([kind,node])
        print(json.dumps([kind,node]), file=sys.stderr, flush=True)
    cp, out = Path('checkpoint'), Path('receipt')
    answer = {}
    try:
        phase = job['phase']
        if phase == 'draft':
            data = job['request']
            f = data['facts']
            charge('retrieve')
            cache = {}
            calculate(f,cache,job['mode'],'draft',charge)
            charge('propose')
            local = dict(f, private_note='SYNTHETIC_WITHDRAWN_CANARY')
            version = 0
            for change in data['updates']:
                if change is None:
                    del local['private_note']
                else:
                    version += 1
                    local.update(kits=change,source=f'order-v{version}')
            approved = {k:local[k] for k in FIELDS}
            charge('save')
            cp.write_bytes(encode(dict(facts=approved,cache=cache,task=data['task'])))
            answer.update(draft=[cache['packs']['value'],cache['labels']['value']])
        elif phase == 'attempt':
            charge('restore')
            raw_checkpoint = cp.read_bytes()
            if hashlib.sha256(raw_checkpoint).hexdigest() != job['checkpoint_digest']:
                return dict(answer={'checkpoint_rejected': True}, events=events)
            state = decode_wire(raw_checkpoint)
            charge('retrieve')
            f, cache = state['facts'], state['cache']
            old = cache['packs']['value']
            changed = calculate(f,cache,job['mode'],'resume',charge)
            charge('propose')
            answer['candidate'] = dict(task=state['task'], source=f['source'],
                packs=cache['packs']['value']+int(job['fault']=='wrong'),old_packs=old,
                labels=cache['labels']['value'],label_origin=cache['labels']['origin'],
                label_receipt=hashlib.sha256(encode(cache['labels'])).hexdigest(),
                invalidated=changed)
            if job['fault'] == 'stale':
                answer['candidate']['source'] = 'order-v0'
            elif job['fault'] == 'private':
                answer['candidate']['private_note'] = 'SYNTHETIC_WITHDRAWN_CANARY'
        else:
            charge(phase)
            answer['inserted'] = write_once(out, job['candidate'])
            if phase == 'replay' and job.get('duplicate'):
                answer['inserted'] = write_once(Path('duplicate-receipt'), job['candidate'])
            answer['stored'] = json.loads(out.read_bytes())
    except Exhausted:
        answer['exhausted'] = True
    return dict(answer=answer, events=events)

def disclosures(state):
    # Exact shape and primitive types: no arbitrary nested strings in a handoff.
    if not isinstance(state, dict) or set(state) != {'facts','cache','task'}:
        return 1
    facts, cache = state['facts'], state['cache']
    if (not isinstance(facts, dict) or set(facts) != FIELDS or
        not isinstance(cache, dict) or set(cache) != set(DEPS) or
        not isinstance(state['task'], str)):
        return 1
    if any(type(facts[k]) is not int or facts[k] < 0 for k in FIELDS-{'source'}):
        return 1
    if facts['size'] <= 0 or not isinstance(facts['source'], str):
        return 1
    for node, record in cache.items():
        if (not isinstance(record, dict) or set(record) != {'inputs','value','origin'}
            or record['origin'] != 'draft' or type(record['value']) is not int
            or not isinstance(record['inputs'], list)
            or len(record['inputs']) != (3 if node == 'required' else 2)
            or any(type(v) is not int for v in record['inputs'][:2])
            or (node == 'required' and record['inputs'][2] != 'order-v0')):
            return 1
    return int(b'SYNTHETIC_WITHDRAWN_CANARY' in encode(state))


def decode_wire(data):
    """Reject ambiguous keys and nonfinite values before admitting child output."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate wire key')
            result[key] = value
        return result

    def invalid(_):
        raise ValueError('nonfinite wire value')

    result = json.loads(data, object_pairs_hook=pairs, parse_constant=invalid)
    # parse_float may overflow even when the spelling is valid JSON.
    encode(result)
    return result


def admit_answer(packet, events, phase):
    """Validate the envelope; result correctness remains the independent oracle's job."""
    if (type(packet) is not dict or set(packet) != {'answer','events'}
            or not same(packet['events'], events) or type(packet['answer']) is not dict):
        raise ValueError('worker trace mismatch')
    answer = packet['answer']
    if set(answer) == {'exhausted'} and answer['exhausted'] is True:
        return answer
    if phase == 'draft':
        draft = answer.get('draft')
        valid = (set(answer) == {'draft'} and type(draft) is list and len(draft) == 2
                 and all(type(v) is int and v >= 0 for v in draft))
    elif phase == 'attempt':
        if set(answer) == {'checkpoint_rejected'} and answer['checkpoint_rejected'] is True:
            return answer
        valid = set(answer) == {'candidate'} and type(answer.get('candidate')) is dict
    elif phase in ('commit','replay'):
        valid = (set(answer) == {'inserted','stored'} and type(answer.get('inserted')) is bool
                 and type(answer.get('stored')) is dict)
    else:
        valid = False
    if not valid:
        raise ValueError('worker trace mismatch')
    return answer


def run(case, mode, expected, task_id, budget=BUDGET):
    expected = dict(expected, task=task_id)
    frozen_checkpoint = expected_checkpoint(case, task_id)
    m = Counter(dict.fromkeys(METRICS,0))
    log = []
    row = dict(id=task_id, mode=mode, verified=False, metrics=m, phases=log)
    with tempfile.TemporaryDirectory() as root:
        start = time.perf_counter_ns()
        def tick(kind):
            if m['sim_tokens']+PRICE[kind] > budget:
                raise Exhausted
            m[kind] += 1
            m['sim_tokens'] += PRICE[kind]
        def call(phase, **args):
            t = time.perf_counter_ns()
            job = dict(mode=mode,phase=phase,left=budget-m['sim_tokens'],**args)
            if phase == 'attempt':
                job['checkpoint_digest'] = hashlib.sha256(encode(frozen_checkpoint)).hexdigest()
            try:
                raw = subprocess.run([sys.executable,'-I','-B',str(Path(__file__).resolve()),
                                      '--worker'],cwd=root,input=encode(job),
                                     capture_output=True,timeout=15)
                stderr = raw.stderr
            except subprocess.TimeoutExpired as exc:
                stderr = exc.stderr or b''
                raw = None
            except OSError:
                stderr = b''
                raw = None
            # Record the phase before touching any checkpoint metadata or reply.
            # A failed stat/read or invalid envelope cannot erase observed work.
            events = []
            record = dict(phase=phase,events=events,
                          cumulative_ns=time.perf_counter_ns()-start,
                          worker_roundtrip_ns=time.perf_counter_ns()-t)
            log.append(record)
            incomplete = not isinstance(stderr, bytes)
            for line in (stderr.splitlines() if isinstance(stderr, bytes) else []):
                try:
                    event = decode_wire(line)
                    if type(event) is not list or len(event) != 2:
                        raise ValueError('event')
                    kind,node = event
                    if type(kind) is not str or type(node) is not str or kind not in PRICE or node not in (DEPS if kind in ('compute','reuse') else ('',)):
                        raise ValueError('event')
                except (ValueError, TypeError, RecursionError):
                    incomplete = True
                    continue
                # Preserve a valid observed event even if accounting cannot finish.
                events.append([kind,node])
                try:
                    tick(kind)
                    if phase == 'attempt' and kind == 'restore':
                        m['checkpoint_bytes_read'] += (Path(root)/'checkpoint').stat().st_size
                    if phase == 'attempt' and kind == 'retrieve':
                        m['context_bytes'] += len(encode(state['facts']))
                        if mode == 'reuse':
                            m['context_bytes'] += len(encode(state['cache']['labels']))
                except (OSError, ValueError, KeyError, TypeError, Exhausted):
                    incomplete = True
            record['cumulative_ns'] = time.perf_counter_ns()-start
            record['worker_roundtrip_ns'] = time.perf_counter_ns()-t

            def unknown():
                # Observed phases remain, but complete resource totals are unknown.
                for key in ('sim_tokens','context_bytes','checkpoint_bytes_read', *PRICE):
                    m[key] = None

            if raw is None or raw.returncode:
                unknown()
                raise ValueError('worker timeout or failure')
            try:
                if incomplete:
                    raise ValueError('worker trace mismatch')
                answer = admit_answer(decode_wire(raw.stdout), events, phase)
            except (ValueError, KeyError, TypeError, RecursionError):
                unknown()
                raise ValueError('worker trace mismatch') from None
            if answer.get('checkpoint_rejected') is True:
                # The worker refused the bytes before parsing or using them.
                m['unsupported'] += 1
                raise ValueError('checkpoint mismatch')
            if answer.get('exhausted') is True:
                raise Exhausted
            return answer
        try:
            request = fixture(case)
            request['task'] = task_id
            m['context_bytes'] += len(encode(request['facts']))
            draft = call('draft',request=request)['draft']
            tick('verify')
            log.append(dict(phase='verify_draft',events=[['verify','']],cumulative_ns=time.perf_counter_ns()-start))
            if not same(draft, [expected['old_packs'],expected['labels']]):
                raise ValueError('draft')
            row['draft'] = draft
            state = json.loads((Path(root)/'checkpoint').read_bytes())
            m['disclosed_fields'] += disclosures(state)
            if m['disclosed_fields']:
                raise ValueError('privacy')
            if not same(state, frozen_checkpoint):
                m['unsupported'] += 1
                raise ValueError('checkpoint mismatch')
            for attempt in range(MAX_TRIES):
                m['retries'] += int(attempt>0)
                fault = {'stale-retry':'stale', 'private-reject':'private'}.get(case[0], 'wrong')
                packet = call('attempt',fault=fault if attempt<request['faults'] else '')
                candidate = packet['candidate']
                tick('verify')
                defects = audit(candidate,expected)
                log.append(dict(phase='verify_attempt',events=[['verify','']],attempt=attempt+1,
                                defects=defects,cumulative_ns=time.perf_counter_ns()-start))
                m.update(defects)
                if defects['disclosed_fields']:
                    raise ValueError('privacy')
                if not any(defects.values()):
                    break
            else:
                raise ValueError('attempt limit')
            first = call('commit',candidate=candidate)
            second = call('replay',candidate=candidate,duplicate=case[0]=='duplicate-reject')
            tick('verify')
            log.append(dict(phase='verify_replay',events=[['verify','']],cumulative_ns=time.perf_counter_ns()-start))
            m['duplicates'] += int((Path(root)/'duplicate-receipt').exists() or second['inserted'] is True)
            if (first['inserted'] is not True or second['inserted'] is not False or m['duplicates'] or
                not same(first['stored'],expected) or not same(second['stored'],expected)):
                raise ValueError('receipt mismatch')
            row.update(verified=True,result=candidate)
        except Exhausted:
            row['failure'] = 'budget'
        except (ValueError, KeyError, TypeError, OSError) as exc:
            # Never copy arbitrary worker exceptions or private payloads to public traces.
            known = {'draft','privacy','attempt limit','receipt mismatch','checkpoint mismatch','worker timeout or failure','worker trace mismatch'}
            row['failure'] = str(exc) if type(exc) is ValueError and str(exc) in known else 'invalid data'
        finally:
            m['elapsed_ns'] = time.perf_counter_ns()-start
    return row

def summarize(rows):
    ids = set()
    for r in rows:
        if (not isinstance(r, dict) or type(r.get('id')) is not str or not r['id']
                or r['id'] in ids or type(r.get('verified')) is not bool
                or not isinstance(r.get('metrics'), dict)):
            raise ValueError('malformed or duplicate task identity')
        ids.add(r['id'])
        for k, v in r['metrics'].items():
            if k not in METRICS or (v is not None and (type(v) is not int or v < 0)):
                raise ValueError('invalid counter')
    count = sum(r['verified'] for r in rows)
    totals = {}
    for key in METRICS:
        values = [r['metrics'].get(key) for r in rows]
        totals[key] = None if None in values else sum(values)
    return dict(started=len(rows),verified=count,totals=totals,
                per_verified={k:v/count if count and v is not None else None
                              for k,v in totals.items()})


class Checks(unittest.TestCase):
    def test_accounting(self):
        rows = [dict(id='a',verified=True,metrics=dict(elapsed_ns=(3+5)*10**9,sim_tokens=70)),
                dict(id='b',verified=False,metrics=dict(elapsed_ns=4*10**9,sim_tokens=30))]
        s = summarize(rows)
        self.assertEqual((s['verified'],s['started']),(1,2))
        self.assertEqual(s['per_verified']['elapsed_ns'],12*10**9)
        self.assertEqual(s['per_verified']['sim_tokens'],100)
        self.assertIsNone(s['totals']['context_bytes'])
        self.assertIsNone(summarize(rows[1:])['per_verified']['sim_tokens'])
        self.assertEqual(summarize(rows[1:])['totals']['sim_tokens'],30)
        with self.assertRaises(ValueError):
            summarize(rows+rows)
    def test_event_accounting(self):
        for mode in MODES:
            r = run(CASES[4],mode,oracle(CASES[4]),'retry')
            events = [e for phase in r['phases'] for e in phase.get('events',[])]
            counts = Counter(kind for kind,node in events)
            for kind in PRICE:
                self.assertEqual(r['metrics'][kind],counts[kind])
            self.assertEqual(r['metrics']['sim_tokens'],
                             sum(r['metrics'][kind]*price for kind,price in PRICE.items()))
            self.assertEqual(r['metrics']['retries'],1)
            self.assertTrue(r['verified'])

    def test_invalid_accounting(self):
        for v in (-1, True, 1.5, float('nan'), float('inf'), '5', []):
            with self.subTest(counter=repr(v)):
                with self.assertRaises(ValueError):
                    summarize([dict(id='t', verified=True, metrics={'sim_tokens':v})])
        for bad in ('', None, 1, [], True):
            with self.assertRaises(ValueError):
                summarize([dict(id=bad, verified=False, metrics={})])
        with self.assertRaises(ValueError):
            summarize([dict(id='t', verified=1, metrics={})])
        self.assertIsNone(summarize([dict(id='t', verified=True,
                                        metrics={'sim_tokens':None})])['per_verified']['sim_tokens'])

    def test_fault_cases(self):
        for mode in MODES:
            for name, failure, counter in [('stale-retry',None,'stale'),
                                           ('private-reject','privacy','disclosed_fields'),
                                           ('duplicate-reject','receipt mismatch','duplicates')]:
                case = next(c for c in CASES if c[0]==name)
                r = run(case, mode, oracle(case), 'fault/'+name)
                self.assertEqual(r.get('failure'), failure)
                self.assertEqual(r['verified'], failure is None)
                self.assertGreater(r['metrics'][counter], 0)
                self.assertNotIn(b'SYNTHETIC_WITHDRAWN_CANARY', encode(r))
                if r['verified']:
                    self.assertEqual(r['result']['task'], r['id'])
                else:
                    self.assertNotIn('result', r)
                self.assertGreater(r['metrics']['sim_tokens'], 0)

    def test_incomplete_worker_trace(self):
        from unittest.mock import patch
        failed = subprocess.CompletedProcess([], 1, b'', b'["retrieve",""]\n')
        with patch('subprocess.run', return_value=failed):
            r = run(CASES[0], 'full', oracle(CASES[0]), 'interrupted')
        self.assertFalse(r['verified'])
        self.assertEqual(r['phases'][0]['events'], [['retrieve','']])
        self.assertIsNone(r['metrics']['sim_tokens'])
        self.assertGreater(r['metrics']['elapsed_ns'], 0)

    def assert_incomplete(self, row, phase):
        self.assertFalse(row['verified'])
        self.assertNotIn('result', row)
        self.assertEqual(row['phases'][-1]['phase'], phase)
        self.assertGreater(row['phases'][-1]['worker_roundtrip_ns'], 0)
        self.assertLessEqual(row['phases'][-1]['cumulative_ns'], row['metrics']['elapsed_ns'])
        for key in ('sim_tokens','context_bytes','checkpoint_bytes_read', *PRICE):
            self.assertIsNone(row['metrics'][key], key)
        self.assertNotIn(b'SYNTHETIC_WITHDRAWN_CANARY', encode(row))
        summary = summarize([row])
        self.assertEqual((summary['started'], summary['verified']), (1,0))
        self.assertIsNone(summary['totals']['sim_tokens'])
        self.assertIsNone(summary['per_verified']['sim_tokens'])

    def test_real_child_checkpoint_failure(self):
        from unittest.mock import patch
        real_run = subprocess.run
        for mode in MODES:
            for defect in ('missing','corrupt'):
                with self.subTest(mode=mode, defect=defect):
                    def wrapper(*args, **kwargs):
                        job = json.loads(kwargs['input'])
                        if job['phase'] == 'attempt':
                            checkpoint = Path(kwargs['cwd'])/'checkpoint'
                            if defect == 'missing':
                                checkpoint.unlink()
                            else:
                                checkpoint.write_bytes(b'SYNTHETIC_WITHDRAWN_CANARY')
                        return real_run(*args, **kwargs)
                    with patch('subprocess.run', side_effect=wrapper):
                        row = run(CASES[0], mode, oracle(CASES[0]), 'checkpoint-failure')
                    if defect == 'missing':
                        self.assert_incomplete(row, 'attempt')
                    else:
                        self.assertFalse(row['verified'])
                        self.assertEqual(row['metrics']['unsupported'], 1)
                        self.assertGreater(row['metrics']['sim_tokens'], 0)
                    self.assertEqual(row['failure'], 'worker timeout or failure' if defect == 'missing' else 'checkpoint mismatch')
                    self.assertEqual(row['phases'][-1]['events'], [['restore','']])
                    self.assertEqual([p['phase'] for p in row['phases']], ['draft','verify_draft','attempt'])

    def test_real_child_malformed_replies(self):
        from unittest.mock import patch
        real_run = subprocess.run
        # Run genuine children and mutate only their transport response; never their source.
        controls = [
            ('attempt', 'list'), ('attempt', 'null'), ('attempt', 'exhausted-false'),
            ('attempt', 'candidate-list'), ('attempt', 'extra'), ('attempt', 'nonfinite'),
            ('attempt', 'duplicate-key'), ('attempt', 'json'), ('attempt', 'event'),
            ('draft', 'list'), ('commit', 'list'), ('replay', 'list'),
        ]
        for mode in MODES:
            for phase, defect in controls:
                with self.subTest(mode=mode, phase=phase, defect=defect):
                    observed = []
                    def wrapper(*args, **kwargs):
                        job = json.loads(kwargs['input'])
                        response = real_run(*args, **kwargs)
                        if job['phase'] != phase:
                            return response
                        self.assertEqual(response.returncode, 0)
                        packet = json.loads(response.stdout)
                        observed.extend(packet['events'])
                        if defect == 'list':
                            packet['answer'] = []
                        elif defect == 'null':
                            packet['answer'] = None
                        elif defect == 'exhausted-false':
                            packet['answer'] = {'exhausted':False}
                        elif defect == 'candidate-list':
                            packet['answer'] = {'candidate':[]}
                        elif defect == 'extra':
                            packet['private'] = 'SYNTHETIC_WITHDRAWN_CANARY'
                        elif defect == 'nonfinite':
                            packet['answer']['candidate']['packs'] = float('inf')
                        elif defect == 'duplicate-key':
                            response.stdout = response.stdout.replace(b'"answer":', b'"answer":null,"answer":', 1)
                            return response
                        elif defect == 'json':
                            response.stdout = b'SYNTHETIC_WITHDRAWN_CANARY'
                            return response
                        elif defect == 'event':
                            response.stderr += b'["retrieve","SYNTHETIC_WITHDRAWN_CANARY"]\n'
                        response.stdout = json.dumps(packet).encode()
                        return response
                    with patch('subprocess.run', side_effect=wrapper):
                        row = run(CASES[0], mode, oracle(CASES[0]), 'bad-response')
                    self.assert_incomplete(row, phase)
                    self.assertEqual(row['failure'], 'worker trace mismatch')
                    self.assertEqual(row['phases'][-1]['events'], observed)
                    self.assertTrue(observed)

    def test_budget_boundaries(self):
        for mode in MODES:
            for budget in (0,1,2,65,66,67,68,69,70,150,220):
                with self.subTest(mode=mode, budget=budget):
                    row = run(CASES[0], mode, oracle(CASES[0]), 'boundary', budget)
                    metrics = row['metrics']
                    self.assertLessEqual(metrics['sim_tokens'], budget)
                    observed = Counter(kind for p in row['phases'] for kind,_ in p['events'])
                    self.assertEqual(metrics['sim_tokens'], sum(PRICE[k]*n for k,n in observed.items()))
                    self.assertEqual(row['verified'], budget >= (138 if mode == 'full' else 129))

    def test_checkpoint_changed_before_worker_read(self):
        from unittest.mock import patch
        real_run = subprocess.run
        for mode in MODES:
            for defect in ('private-facts', 'private-root', 'stale'):
                with self.subTest(mode=mode, defect=defect):
                    case = next(c for c in CASES if c[0]=='same-packs')
                    def wrapper(*args, **kwargs):
                        job = json.loads(kwargs['input'])
                        if job['phase'] == 'attempt':
                            path = Path(kwargs['cwd'])/'checkpoint'
                            state = json.loads(path.read_bytes())
                            if defect == 'private-facts':
                                state['facts']['private_note'] = 'SYNTHETIC_WITHDRAWN_CANARY'
                            elif defect == 'private-root':
                                state['private_note'] = 'SYNTHETIC_WITHDRAWN_CANARY'
                            else:
                                state['facts']['kits'] -= 1
                            path.write_bytes(encode(state))
                        return real_run(*args, **kwargs)
                    with patch('subprocess.run', side_effect=wrapper):
                        row = run(case, mode, oracle(case), 'changed')
                    self.assertFalse(row['verified'])
                    self.assertEqual(row['failure'], 'checkpoint mismatch')
                    self.assertEqual(row['phases'][-1]['phase'], 'attempt')
                    self.assertEqual(row['phases'][-1]['events'], [['restore','']])
                    self.assertEqual(row['metrics']['unsupported'], 1)
                    self.assertNotIn('result', row)
                    self.assertNotIn(b'SYNTHETIC_WITHDRAWN_CANARY', encode(row))

    def test_duplicate_conflict(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/'result'
            self.assertTrue(write_once(p,1))
            self.assertFalse(write_once(p,2))
            self.assertEqual(p.read_bytes(),b'1')
    def test_independent_work_and_replay(self):
        for mode in MODES:
            r = run(CASES[0],mode,oracle(CASES[0]),'a')
            self.assertTrue(r['verified'])
            self.assertEqual(r['draft'],[8,8])
            self.assertEqual([r['result'][k] for k in ('packs','labels')],[6,8])
            self.assertEqual(r['metrics']['duplicates'],0)
            self.assertIn(['reuse' if mode=='reuse' else 'compute','labels'],
                          next(p['events'] for p in r['phases'] if p['phase']=='attempt'))
    def test_wrong_evidence(self):
        e = oracle(CASES[0])
        for change in [dict(source='order-v0'),dict(label_origin='resume'),
                       dict(invalidated=['required']),dict(packs=8)]:
            self.assertTrue(any(audit(dict(e,**change),e).values()))
        self.assertEqual(audit(dict(e, packs=6.0),e)['wrong'],1)
    def test_withdrawal(self):
        self.assertGreater(disclosures(dict(facts={'private_note':'x'},cache={})),0)
    def test_budget_survives_restart(self):
        r = run(CASES[0],'reuse',oracle(CASES[0]),'a',70)
        self.assertEqual(r['failure'],'budget')
        self.assertEqual(r['metrics']['restore'],1)
        self.assertLessEqual(r['metrics']['sim_tokens'],70)
        self.assertGreater(r['metrics']['checkpoint_bytes_read'],0)
    def test_failed_attempt_cost(self):
        r = run(CASES[-1],'full',oracle(CASES[-1]),'a')
        self.assertFalse(r['verified'])
        self.assertEqual(r['metrics']['wrong'],2)
        self.assertEqual(r['metrics']['compute'],12)
        self.assertEqual(r['metrics']['commit'],0)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--test',action='store_true')
    parser.add_argument('--json',type=Path)
    parser.add_argument('--rounds',type=int,default=2)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 10:
        parser.error('rounds must be between 1 and 10')
    tests = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(Checks))
    if not tests.wasSuccessful():
        return 1
    if args.test:
        return 0
    frozen = [oracle(c) for c in CASES]
    rows = []
    for n in range(args.rounds):
        for i,case in enumerate(CASES):
            for mode in (MODES if (n+i)%2==0 else MODES[::-1]):
                rows.append(run(case,mode,frozen[i],f'{n+1}/{case[0]}'))
    report = dict(protocol='https://github.com/MsElysia/Elysia/issues/294',
        script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        python=sys.version.split()[0],os=platform.system(),rounds=args.rounds,
        cases=list(map(fixture,CASES)),expected=frozen,tests_passed=tests.testsRun,
        budget_sim_tokens=BUDGET,prices=PRICE,attempt_limit=MAX_TRIES,
        notes=['Synthetic arithmetic, no model. Deliberate wrong, stale, privacy and duplicate faults; three terminal failures per round.',
               'elapsed_ns includes subprocess startup through terminal check, excludes setup and cleanup.',
               'context_bytes counts compact JSON facts per proposal plus reused label record on resume.',
               'Simulated tokens use fixed event prices. Actual model tokens and energy unknown.',
               'Null per verified means undefined at zero successes or unknown numerator. Other nulls mean unknown.',
               'Replay re-delivers the same verified candidate to a fresh receipt writer.',
               'Invalidated required, shortage and packs depend on the superseded order.',
               'Full mode recomputes all nodes and retains the original label receipt if unchanged.',
               'Phase events include charged worker work even on failed attempts; incomplete worker traces mark resource totals unknown.',
               'Worker processes are local stand-ins, not models. No actual Elysia runtime is exercised.',
               'Context bytes are a JSON payload proxy, not tokenizer measurements or complete IPC bytes.'],
        measurement_units=dict(elapsed_ns='measured wall nanoseconds', sim_tokens='simulated tokens',
            context_bytes='synthetic JSON payload bytes', checkpoint_bytes_read='attempted checkpoint bytes',
            other_metrics='event or defect counts'),
        actual_model_tokens=None,energy_joules=None,summary={},tasks=rows)
    for mode in MODES:
        s = summarize([r for r in rows if r['mode']==mode])
        report['summary'][mode] = s
        print(mode,s)
    if args.json:
        with args.json.open('x',encoding='utf-8') as out:
            json.dump(report,out,indent=2,allow_nan=False)
    return int(any(r['verified'] != (r['id'].split('/')[1] not in {'forced-failure','private-reject','duplicate-reject'}) for r in rows))

if __name__ == '__main__':
    if sys.argv[1:] == ['--worker']:
        print(json.dumps(worker(json.load(sys.stdin))))
    else:
        sys.exit(main())
