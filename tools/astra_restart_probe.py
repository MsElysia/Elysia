"""Disposable restart experiment for trusted local checkouts. Requires Node and Python.
The browser DOM and HTTP transport are stand-ins. No server or real files are uploaded.
"""
import argparse
import ast
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]

# Run only in child processes with synthetic files and a new temporary memory root.
WORKER = r'''
import hashlib, json, os, sys, types
from pathlib import Path
root,store,action,name = sys.argv[1:]
package = types.ModuleType('project_guardian')
package.__path__ = [str(Path(root)/'project_guardian')]
sys.modules['project_guardian'] = package
sys.path.insert(0,root)
from project_guardian.document_ingestion import DocumentLibrary
from project_guardian.memory import MemoryCore
mem = MemoryCore(store, enable_timeline_logging=False, enable_vector_search=False)
lib = DocumentLibrary(mem)

def integrity_case(mode):
    import hashlib
    from project_guardian.document_ingestion import extract_chunks
    from project_guardian.local_memory_chat import build_context_from_adapter
    from project_guardian.restricted_runtime_adapter import (
        API_PREFIX, LocalPrincipal, OPERATOR_FACT_PERMISSIONS, RestrictedRuntimeAdapter,
    )

    def reopen(permissions=OPERATOR_FACT_PERMISSIONS):
        return RestrictedRuntimeAdapter(
            principals=[LocalPrincipal('fixture', 'offline', permissions)],
            memory_filepath=store)

    def signature(text, meta):
        keys = ('source_id', 'processing_version', 'chunk_id', 'chunk_number',
                'page', 'start', 'end', 'content_sha256')
        return tuple(meta[k] for k in keys) + (hashlib.sha256(text.encode()).hexdigest(),)

    raw = b'preface ' * 180 + b'Meridian color violet. ' + b'appendix ' * 170
    path = Path(store)
    source = lib.import_bytes('sample.txt', raw)['source_id']
    control = lib.import_bytes('other.txt', b'Juniper control')['source_id']
    original = lib.root / (source + '.txt')
    if original.read_bytes() != raw:
        raise RuntimeError('unexpected original')
    expected = sorted(signature(t, m) for t, m in extract_chunks(original, '.txt', source)['chunks'])
    rows = json.loads(path.read_text(encoding='utf-8'))

    def chunks(items):
        return [r for r in items if r.get('category') == 'document_chunk'
                and r['metadata']['source_id'] == source]

    first, middle, _ = sorted(chunks(rows), key=lambda r: r['metadata']['chunk_number'])
    if 'Meridian' not in middle['thought']:
        raise RuntimeError('fixture layout changed')
    if mode == 'missing':
        rows.remove(middle)
    elif mode == 'repeat':
        rows[rows.index(middle)] = first
    elif mode in ('changed', 'rehashed'):
        middle['thought'] = middle['thought'].replace('violet', 'orange')
        if mode == 'rehashed':
            middle['metadata']['content_sha256'] = hashlib.sha256(middle['thought'].encode()).hexdigest()
    elif mode == 'no_original':
        original.unlink()
    path.write_text(json.dumps(rows), encoding='utf-8')
    if mode == 'denied':
        adapter = reopen(OPERATOR_FACT_PERMISSIONS - {'facts.retrieve'})
        response = adapter.handle('POST', API_PREFIX + '/facts/retrieve',
                                  {'x-elysia-identity':'fixture', 'x-elysia-token':'offline'},
                                  {'query':'Meridian'})
        if response.status != 403:
            raise RuntimeError('expected denial')
        return dict(case=mode, facts_status=response.status)

    adapter = reopen()
    library = DocumentLibrary(adapter.memory)
    name = 'copy.txt' if mode == 'renamed' else 'sample.txt'
    incoming = raw.replace(b'violet', b'yellow') if mode == 'new_version' else raw
    known = library.preview_bytes(name, incoming)['already_imported']
    receipt = library.import_bytes(name, incoming)
    if receipt['source_id'] != 'doc_' + hashlib.sha256(incoming).hexdigest():
        raise RuntimeError('unexpected source identity')
    adapter = reopen()
    library = DocumentLibrary(adapter.memory)
    if not any(r['source_id'] == control for r in library.search('Juniper')):
        raise RuntimeError('unrelated source missing')
    actual = sorted(signature(r['thought'], r['metadata']) for r in chunks(adapter.memory.memory_log))
    query = 'Meridian color'
    hits = library.search(query, context_distinct=True)
    evidence = build_context_from_adapter(adapter, query, {})['evidence']
    excerpts = [h['text'] for item in evidence for h in item.get('highlights', [])]
    return dict(case=mode, known=known, duplicate=receipt['duplicate'],
                original=original.exists() and original.read_bytes() == raw,
                count=len(actual), matches=actual == expected,
                hashes=all(s[-1] == s[-2] for s in actual),
                search=any(r['source_id'] == source for r in hits),
                chat=[c for c in ('violet', 'orange', 'yellow') if any(c in t for t in excerpts)])


if action == 'integrity':
    import contextlib, io
    with contextlib.redirect_stdout(io.StringIO()):
        result = integrity_case(name)
    print(json.dumps(result))
    sys.exit()

def raw(k):
    return ('Meridian record '+k+' sample').encode()
keys = {'doc_'+hashlib.sha256(raw(k)).hexdigest():k for k in 'ABC'}
if action == 'inspect':
    rows = lib.receipts()
    chunks = sorted(keys[x['metadata']['source_id']] for x in mem.memory_log
                    if x.get('category') == 'document_chunk')
    visible = sorted(keys[x['source_id']] for x in lib.search('Meridian',context_distinct=True))
    print(json.dumps(dict(chunks=''.join(chunks),visible=''.join(visible),
                          state={keys[r['source_id']]:r['status'] for r in rows},
                          attempts={keys[r['source_id']]:r['attempt'] for r in rows})))
elif action == 'preview':
    print(json.dumps(lib.preview_bytes(name+'.txt',raw(name))))
else:
    if action == 'interrupt':
        save = lib._save
        def stop(category, text, meta):
            save(category,text,meta)
            if category == 'document_chunk':
                os._exit(74)
        lib._save = stop
    print(json.dumps(lib.import_bytes(name+'.txt',raw(name))))
'''

JS = r"""
const fs = require('node:fs'), vm = require('node:vm');
const {spawnSync} = require('node:child_process');
const [python,worker,root,store,source,mode,phase] = process.argv.slice(1);
function call(action,key='') {
  const r = spawnSync(python,['-B',worker,root,store,action,key],{encoding:'utf8',timeout:30000});
  if (action==='interrupt' && r.status===74) return null;
  if (r.status!==0) throw Error(r.stderr || 'worker failed');
  return JSON.parse(r.stdout.trim().split('\n').at(-1));
}
const elems={}, get=id=>elems[id]??={textContent:'',addEventListener(k,f){this[k]=f}};
const w={refreshDocumentLibrary(){}}, posts=[],duplicates=[];
async function fetch(url,options) {
  const k=options.body.file.name[0];
  if(url==='/api/documents/preview') {
    const preview=call('preview',k);
    return {ok:true,json:async()=>({success:true,preview})};
  }
  if(url!=='/api/documents') throw Error(url);
  posts.push(k);
  const event=phase==='initial' && k==='B' ? mode : '';
  if(event==='failure') return {ok:false,json:async()=>({success:false,error:'fixture'})};
  const document=call(event==='interrupt'?'interrupt':'save',k);
  if(document===null || event==='lost') throw Error('response unavailable');
  if(document.duplicate) duplicates.push(k);
  return {ok:true,json:async()=>({success:true,document})};
}
vm.runInNewContext(fs.readFileSync(source,'utf8'),{window:w,document:{getElementById:get},
  restrictedUploadHeaders:()=>({}),FormData:class{append(key,file){this.file=file}},fetch});
(async()=>{
  const queue=()=>w._documentPreviewQueue.map(x=>x.file.name[0]).join('');
  const start=queue(), before=call('inspect');
  get('document-files').files=Array.from('ABC',k=>({name:k+'.txt'}));
  await w.previewSelectedDocuments();
  const known=w._documentPreviewQueue.filter(x=>x.preview.already_imported).map(x=>x.file.name[0]).join('');
  const ready=queue();
  // Synthetic comparison only. The fixed fixture has one searchable chunk per file.
  const hold=[];
  if(phase==='compare') {
    w._documentPreviewQueue=w._documentPreviewQueue.filter(x=>{
      if(!x.preview.already_imported) return true;
      const k=x.file.name[0];
      if(!before.visible.includes(k) || !before.chunks.includes(k)) hold.push(k);
      return false;
    });
  }
  const saving=w.savePreviewedDocuments();
  if(phase==='initial' && mode==='cancel') w._cancelDocumentQueue=true;
  await saving;
  console.log(JSON.stringify({mode,phase,start,before,known,ready,hold:hold.join(''),posts:posts.join(''),
    duplicates:duplicates.join(''),remaining:queue(),after:call('inspect')}));
})().catch(e=>{console.error(e);process.exitCode=1;});
"""


def queue_code(ui):
    path = ui / 'project_guardian/ui_control_panel.py'
    module = ast.parse(path.read_text(encoding='utf-8'))
    template = next(ast.literal_eval(n.value) for n in module.body
                    if isinstance(n, ast.Assign) and any(
                        getattr(t, 'id', None) == 'CONTROL_PANEL_TEMPLATE' for t in n.targets))
    start = template.index('window._documentPreviewQueue = [];')
    return template[start:template.index('window.searchImportedDocuments = function()', start)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', type=Path, default=ROOT)
    parser.add_argument('--ui', type=Path, default=ROOT)
    parser.add_argument('--integrity', action='store_true', help='Run Python-only receipt diagnostics')
    args = parser.parse_args()
    if args.integrity:
        for mode in ('clean', 'missing', 'repeat', 'changed', 'rehashed', 'no_original',
                     'renamed', 'new_version', 'denied'):
            with tempfile.TemporaryDirectory() as d:
                store = Path(d) / 'memory.json'
                store.write_text('[]', encoding='utf-8')
                result = subprocess.run([sys.executable, '-B', '-c', WORKER, str(args.backend.resolve()),
                                str(store), 'integrity', mode], cwd=d, check=True, timeout=90,
                               stdout=subprocess.PIPE, text=True)
                print(json.dumps(json.loads(result.stdout.splitlines()[-1])))
        return
    code = queue_code(args.ui)
    cases = [('success','ABC'),('failure','AC'),('cancel','A'),
             ('lost','ABC'),('interrupt','AC'),('missing_chunk','AC')]
    for mode, expected in cases:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            worker, source, store = root/'worker.py', root/'queue.js', root/'memory.json'
            worker.write_text(WORKER, encoding='utf-8')
            source.write_text(code, encoding='utf-8')
            store.write_text('[]', encoding='utf-8')
            rows = []
            for phase in ('initial','reselect','compare'):
                if phase != 'initial':
                    store = root / (phase + '.json')
                    store.write_bytes(snapshot)

                result = subprocess.run(
                    ['node','-e',JS,sys.executable,str(worker),str(args.backend.resolve()),
                     str(store),str(source),mode,phase],check=True,timeout=180,cwd=root,
                    stdout=subprocess.PIPE,text=True)
                rows.append(json.loads(result.stdout))
                print(json.dumps(rows[-1]),flush=True)
                if phase == 'initial':
                    snapshot = store.read_bytes()
                    if mode == 'missing_chunk':
                        # Remove B's single chunk from the disposable test copy only.
                        items = json.loads(snapshot)
                        keep = [e for e in items if not (
                            e.get('category') == 'document_chunk'
                            and e['metadata']['filename'] == 'B.txt')]
                        if len(keep) != len(items) - 1:
                            raise RuntimeError('fixture changed')
                        snapshot = json.dumps(keep).encode()
            initial, normal, comparison = rows
            if normal['before'] != comparison['before'] or normal['before']['visible'] != expected:
                raise SystemExit('unexpected recovery baseline: ' + mode)
            if mode == 'missing_chunk':
                print(json.dumps({
                    'diagnostic': 'receipt_without_chunk',
                    'identified_as_known': 'B' in normal['known'],
                    'duplicate_acknowledged': 'B' in normal['duplicates'],
                    'restored_to_search': 'B' in normal['after']['visible'],
                    'fixture_review': comparison['hold'],
                }))
                if comparison['hold'] != 'B' or comparison['posts']:
                    raise SystemExit('review missing content before trusting the receipt')
                continue
            for row in (normal, comparison):
                final = row['after']
                if (initial['after'] != row['before'] or row['known'] != expected
                        or final['visible'] != 'ABC' or final['chunks'] != 'ABC'
                        or row['remaining'] or set(final['state'].values()) != {'completed'}):
                    raise SystemExit('unexpected restart outcome: ' + mode)
            if comparison['posts'] != ''.join(k for k in 'ABC' if k not in expected):
                raise SystemExit('unexpected comparison saves: ' + mode)
            if mode == 'interrupt' and (initial['after']['state'].get('B') != 'processing'
                    or initial['after']['chunks'] != 'ABC' or normal['after']['attempts']['B'] != 2):
                raise SystemExit('interrupted write was not exercised or recovered')


if __name__ == '__main__':
    main()
