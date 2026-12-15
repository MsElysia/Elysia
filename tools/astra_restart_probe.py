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
    args = parser.parse_args()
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
