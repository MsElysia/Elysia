"""Offline queue contract check. Use only trusted checkouts with Python 3 and Node.

Pass --backend and --ui checkout roots. No live server, provider or installed store.
The DOM and transport are simulated. Each real importer call runs in a fresh process.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]

JS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const {execFileSync} = require('node:child_process');
const [python, worker, root, ui, store, mode] = process.argv.slice(1);
const src = fs.readFileSync(ui, 'utf8');
const start = src.indexOf('window._documentPreviewQueue = [];');
const end = src.indexOf('window.searchImportedDocuments = function()', start);
if (start < 0 || end < 0) throw Error('queue boundaries changed');
function call(operation, key='') {
  const data = execFileSync(python, ['-B',worker,root,store,operation,key],
    {encoding:'utf8',timeout:30000});
  return JSON.parse(data.trim().split('\n').at(-1));
}
const elements = {};
const get = id => elements[id] ??= {textContent:'', addEventListener(k,f){this[k]=f;}};
const input = get('document-files'), save = get('document-import-button');
const w = {refreshDocumentLibrary(){}};
const attempts = [], duplicates = [];
let retry = false;
async function fetch(url, options) {
  const k = options.body.file.name[0];
  if (url === '/api/documents/preview') {
    const preview = call('preview', k);
    return {ok:true,json:async()=>({success:true,preview})};
  }
  if (url !== '/api/documents') throw Error('unexpected request');
  attempts.push(k);
  if (!retry && mode==='failure' && k==='B')
    return {ok:false,status:503,json:async()=>({success:false,error:'fixture'})};
  const document = call('save', k);
  if (document.duplicate) duplicates.push(k);
  if (!retry && mode==='lost' && k==='B') throw Error('reply lost after persistence');
  return {ok:true,json:async()=>({success:true,document})};
}
vm.runInNewContext(src.slice(start,end), {window:w,document:{getElementById:get},
  restrictedUploadHeaders:()=>({}), FormData:class{append(key,file){this.file=file;}}, fetch});
(async()=>{
  input.files = ['A','B','C'].map(k=>({name:k+'.txt'}));
  await w.previewSelectedDocuments();
  const before = call('inspect');
  if (mode==='switch') {input.files=[{name:'D.txt'}];input.change?.();}
  const saving = w.savePreviewedDocuments();
  if (mode==='cancel') w._cancelDocumentQueue=true;
  if (mode==='double') await w.savePreviewedDocuments();
  if (mode==='drop') await w.importSelectedDocuments([{name:'D.txt'}]);
  await saving;
  const first = attempts.join('');
  const pending = w._documentPreviewQueue.map(i=>i.file.name[0]).join('');
  const during = call('inspect');
  retry=true;
  attempts.length=0;
  if (!save.disabled) await w.savePreviewedDocuments();
  const after = call('inspect');
  console.log(JSON.stringify({mode,first,pending,retry:attempts.join(''),
    duplicates:duplicates.join(''),before,during,after,empty:w._documentPreviewQueue.length===0}));
})().catch(e=>{console.error(e);process.exitCode=1;});
"""

WORKER = '''
from pathlib import Path
import sys,json,types,hashlib
root,store,operation,key = sys.argv[1:]
sys.path.insert(0,root)
package=types.ModuleType("project_guardian")
package.__path__=[str(Path(root)/"project_guardian")]
sys.modules["project_guardian"]=package
from project_guardian.memory import MemoryCore
from project_guardian.document_ingestion import DocumentLibrary
memory=MemoryCore(store,enable_timeline_logging=False,enable_vector_search=False)
library=DocumentLibrary(memory)
def raw(k):
    return ("Synthetic itinerary stop "+k+" only.").encode()
if operation=="inspect":
    ids={"doc_"+hashlib.sha256(raw(k)).hexdigest():k for k in "ABCD"}
    receipts=library.receipts()
    complete=[ids[x["source_id"]] for x in receipts if x["status"]=="completed"]
    chunks=[ids[x["metadata"]["source_id"]] for x in memory.memory_log
            if x.get("category")=="document_chunk"]
    if sorted(chunks)!=sorted(complete) or len(complete)!=len(receipts):
        raise RuntimeError("unexpected chunks or incomplete receipt")
    print(json.dumps("".join(sorted(complete))))
elif operation in ("preview","save") and key in ("A","B","C","D"):
    fn=library.preview_bytes if operation=="preview" else library.import_bytes
    print(json.dumps(fn(key+".txt",raw(key))))
else:
    raise ValueError(operation)
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', type=Path, default=ROOT)
    parser.add_argument('--ui', type=Path, default=ROOT)
    args = parser.parse_args()
    ui = args.ui.resolve() / 'project_guardian/ui_control_panel.py'
    # first requests, queued, retry requests, duplicate responses, saved before retry, final
    normal = ('ABC', '', '', '', 'ABC', 'ABC')
    cases = {
        'all': normal, 'double': normal, 'drop': normal,
        'switch': ('', '', '', '', '', ''),
        'failure': ('ABC', 'B', 'B', '', 'AC', 'ABC'),
        'cancel': ('A', 'BC', 'BC', '', 'A', 'ABC'),
        'lost': ('ABC', 'B', 'B', 'B', 'ABC', 'ABC'),
    }
    failed = []
    for mode, expected in cases.items():
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / 'worker.py'
            worker.write_text(WORKER, encoding='utf-8')
            store = Path(tmp) / 'memory.json'
            store.write_text('[]', encoding='utf-8')
            result = subprocess.run(
                ['node', '-e', JS, sys.executable, str(worker), str(args.backend.resolve()),
                 str(ui), str(store), mode], text=True, stdout=subprocess.PIPE,
                check=True, timeout=180, cwd=tmp)
            row = json.loads(result.stdout)
            actual = tuple(row[k] for k in ('first','pending','retry','duplicates','during','after'))
            row['pass'] = actual == expected and not row['before'] and row['empty']
            if not row['pass']:
                failed.append(mode)
            print(json.dumps(row), flush=True)
    if failed:
        raise SystemExit('Queue behavior failed: ' + ', '.join(failed))


if __name__ == '__main__':
    main()
