# Read-only offline test readiness

Use this preflight before assigning independent TEST when the runner's
interpreter or package cache may have changed. It is not an installer, a
replacement test runner, or an acceptance receipt. The existing
[scripts/run_windows_intel_rc_tests.py](../scripts/run_windows_intel_rc_tests.py)
and [trusted-memory acceptance](TRUSTED_MEMORY_ACCEPTANCE.md) remain unchanged.

## 1. Identify the selected interpreter and exact source

Use an already available, trusted Python executable (prefer the existing
Python 3.12 test environment used by the RC workflow), not the operational
release environment. Work on a disposable, exact-head checkout only. Record
`git rev-parse HEAD` and `git status --porcelain` separately. A partial source
retrieval needs exact Git blob verification and must be labeled partial.

From the diagnostic checkout:

```text
python -I -B scripts/check_offline_test_readiness.py --profile review-pytest --profile receipt-pytest --profile flask-memory
```

To inspect a different disposable checkout, use its explicit path with
`--root` (including the parked candidate checkout for the storage test).
Use `--profile review-storage` there; that new test is not on canonical while
the candidate is parked. Use `--profile startup-stdlib` for the existing
pure-standard-library startup tests or `--profile rc-slice` for the existing
RC runner's direct prerequisites and literal list of test files. Use
`--profile document-focused` for the direct document preview/advice test
inventory described in section 4. With no profile the report checks all
groups, including candidate-specific source.

The script uses only the standard library, checks top-level module discovery
and installed distribution metadata independently, and reports versions.
It does not import third-party packages, load pytest plugins, execute the app,
run tests, start providers, or access the network. The document-focused
profile also performs a read-only Node executable PATH lookup; it does not
execute Node or disclose its path. `-I -B` excludes inherited
Python search paths and bytecode writes; use the same trusted interpreter
environment for actual testing and disclose any intentionally different
environment. A discoverable module plus metadata does not prove version
compatibility, a complete transitive closure, or a successful import.

- `PREREQUISITES_DISCOVERABLE`: the named direct prerequisites and required
  source files were found. Actual execution still required.
- `BLOCKED`: a package/module, source file, RC test list or required
  executable lookup is missing or incomplete. Exit 2 if any selected
  subset is blocked; otherwise exit 0.
- `acceptance: NOT_RUN` and `tests_executed: false` always. A zero exit is
  **not** a TEST pass or release authorization.

## 2. Check existing offline supplies without installing

If a trusted cache or wheelhouse is already known, add
`--cache-dir /path/to/cache` and/or `--wheelhouse /path/to/wheels`.
The cache check reports missing, empty, present (not resolved), unavailable,
or not inspected. The wheelhouse lists only matching distribution filenames;
it does not validate hashes, compatibility, dependency closure, or even wheel
contents. It never treats a cached filename as an installed package and
never reports a successful resolver run. The diagnostic does not search the
operator's machine or print private absolute paths.

Compare versions against the existing [core requirements](../requirements.txt),
[alternate UI requirements](../requirements-ui.txt), and
[document requirements](../requirements-documents.txt). The RC workflow also
declares reportlab; FastAPI form tests require python-multipart and the
TestClient needs httpx. The preflight intentionally does not change dependency
manifests, resolve packages, or request downloads. Optional vector models/OCR
are not prerequisites for these scoped checks.

If an installed approved interpreter already contains the missing packages,
re-run the preflight there. If no such interpreter is available, report
the missing names, cache evidence, exact candidate SHA, and which subsets
can actually run. Do not repeatedly invoke an unavailable resolver, use
untrusted wheels, create fake pytest shims, silently switch to a different
runtime, or count compilation/collection as behavioral evidence. No paid
CI or installation is authorized by this diagnostic.

## 3. Run real tests only after the preflight

From a separately verified exact candidate checkout with disposable fixture
data and actual dependencies, use the repository's existing commands, for
example:

```text
python -B -m pytest -q tests/test_review_decision_endpoints.py tests/test_review_queue.py tests/test_review_queue_smoke.py tests/test_approval_store_smoke.py tests/test_approval_history_integrity.py tests/test_approval_history_missing.py
python -B -m pytest -q tests/test_document_search_receipt_freshness.py tests/test_composition_outcome_feedback.py
python -B -m pytest -q tests/test_memory_storage_refusal_contract.py tests/test_memory_storage_admission.py
python -B -m unittest discover -s tests -p test_review_storage_admission.py -v
python -I -B -m unittest discover -s tests -p test_contained_startup_prewrite.py -v
```

Run the storage test only on its exact candidate where that test exists.
The commands are examples of focused tests, not a complete acceptance list:
follow the current dispatch and independent test plan. Some suites eagerly
load the Guardian package and need additional runtime dependencies, while
some existing tests explicitly isolate the package namespace. Report any
such harness and resulting scope. Do not substitute implementations or
claim full startup coverage from a partial checkout.

Record actual counts, skips, failures, environment and exact SHA in the
existing relay. A stdlib-only subset may pass while review/receipt pytest
is blocked; that is partial evidence, not authorization to integrate a
parked candidate. Native Windows behavior, installed acceptance, governance
and release restrictions still require their separate gates.

## 4. Recover a blocked focused document TEST

Use this checklist when the exact candidate needs authenticated document
preview/advice/save tests but the independent runner cannot start. A green
general RC, a FIX receipt, standalone Node, extracted route AST, or a
standard-library fixture cannot substitute for the actual focused Flask
tests. For example, [PR #376](https://github.com/MsElysia/Elysia/pull/376)
was parked after the existing hosted RC passed but neither platform ran
the two focused suites; the independent runner lacked Flask/pytest and
subsequently failed configuration. See the
[blocked TEST receipt](https://github.com/MsElysia/Elysia/pull/376#issuecomment-8266329093).
This guide does not resume that PR or authorize a new CI run.

### A. Pin the source and fixtures

1. Read the live assignment and parked checkpoint in #212 (issue body, not
   the full comment history), #11 and the separate #233 lane. Record the
   requested BASE, candidate commit, tree and PR; inspect the exact compare.
   For the historical #376 checkpoint only: BASE
   `989b99a90cf4ac83d78b566631cc0b9b743fd1b6`, HEAD
   `e00164f96b454fa0cab26ce595adb955bb5270bd`, tree
   `9b249014d7ddba04336d225c117c212c92d4b40c`. Recheck current refs
   before reuse; the example is not a dispatch.
2. Prefer a separate, clean, disposable checkout per revision, retrieved
   through authorized GitHub access. From its root record:

   ```text
   git rev-parse HEAD "HEAD^{tree}"
   git status --porcelain
   git ls-tree -r HEAD
   ```

   Confirm the identity against the remote commit/tree, not merely a branch
   name or archive filename. Hash the actual exercised files (for example
   `git hash-object --no-filters tests/test_document_exact_chunk_preview.py`)
   against the exact revision's blob IDs. Recheck after execution, and record
   checkout transformations if any; use byte-exact source for exact-blob
   claims. For a scoped reconstruction without Git metadata, record the
   authorized pinned per-path receipts and hashes instead, count verified
   and omitted files, and label it **partial**. An old ZIP or a truncated
   compare is not proof that unlisted files are current.
3. Verify the whole exercised dependency/fixture closure, not only the
   changed files. At minimum the two focused Python suites import helpers
   from `tests/test_control_panel_restricted_runtime.py`,
   `tests/test_conversation_store_containment.py`,
   `tests/test_ea11a_local_chat_circuit.py`, and
   `tests/test_document_ai_suggestion.py`. Include the actual dashboard,
   document ingestion, MemoryCore, local transport, restricted adapter and
   their runtime imports/configuration; `pytest.ini`, `tests/conftest.py`,
   `tests/test_document_exact_chunk_preview_ui.js` and
   `tests/test_document_save_queue.js` are part of the focused test
   environment. For adjacent association/admission tests also verify
   `tests/test_structured_memory_answer.py`,
   `scripts/accept_local_documents_search_windows.py` and
   `scripts/accept_document_task_execution_windows.py` at the same revision.
   This list is a starting point, not a complete dependency manifest.
   Missing or stale fixtures must be retrieved exactly, not replaced with
   mocks or a different implementation to make tests green.

### B. Prove a trusted runner is actually available

Use an existing approved isolated test interpreter with real installed
packages and a trusted Node executable, preferably the RC's Python 3.12
environment. From the verified diagnostic checkout root, use the focused
profile against the exact disposable candidate checkout (replace the path
placeholder). This also works when the parked candidate predates the new
profile; do not modify that checkout just to run the diagnostic. Then run
the remaining read-only commands using the same trusted environment;
`python` must resolve to that same selected executable in every command:

```text
python -I -B scripts/check_offline_test_readiness.py --profile document-focused --root "PATH_TO_DISPOSABLE_HEAD"
python -I -B -c "import sys, shutil, pytest, flask, werkzeug, flask_socketio, requests; from importlib.metadata import version; print(sys.version.split()[0]); print({n: version(n) for n in ('pytest', 'Flask', 'Werkzeug', 'Flask-SocketIO', 'requests')}); assert shutil.which('node'), 'Node is required'"
node --version
```

The `document-focused` profile lists pytest, Flask, Werkzeug, Flask-SocketIO
and requests by both module discovery and distribution metadata, checks
the two focused Python suites and their directly named helper/runtime/JS
and configuration files, and lists Node in `unavailable_executables` if
its PATH lookup fails. An empty list is discovery only, not Node version
or trust evidence. The profile is a direct inventory, not a complete
fixture/import closure or hash verification; adjacent regression files
still need their own receipts. Read missing files and dependencies
separately; the import probe checks real imports, not compatibility with
every test. In a partial checkout retrieve the
missing verified files or explicitly account for the unexercised subset.
Use the selected interpreter and environment for both checks and tests;
`-I` ignores inherited `PYTHONPATH`, including a packages-only target
directory. An environment depending on an explicitly approved dependency
path must be separately identified, with imports and package provenance
verified in that same test configuration; never silently reuse another
workspace's packages or drop isolation just to obtain a green result.
Record interpreter identity locally (redact private paths in public
evidence), version, OS, Node version, dependency versions and the source
receipts. A failed executor initialization is a runner blocker, not a
candidate failure. Do not retry unchanged configuration, download unknown
packages, start a model, or assume a wheel filename proves readiness.

### C. Execute the real focused suites, then regressions

Use disposable synthetic fixture data, actual Flask/Werkzeug test clients
and the repository's existing local-model transport mocks; no live Ollama,
provider, operational memory, credential, hosted runner or external network
operation. Keep user/home/data/temp locations outside operational state,
and use the available trusted offline sandbox/network fence. Record its
actual coverage, including subprocess limitations. Do not pass real
operator tokens into tests. From the candidate checkout root:

```text
python -B -X utf8 -m pytest -q tests/test_document_exact_chunk_preview.py tests/test_document_ai_suggestion.py
node --test tests/test_document_exact_chunk_preview_ui.js tests/test_document_association_ui.js tests/test_document_library_refresh_ui.js tests/test_document_save_queue.js tests/test_document_search_budget_ui.js
python -B -X utf8 -m pytest -q tests/test_document_ingestion_workflow.py tests/test_document_association_circuit.py tests/test_document_admission_contract.py tests/test_document_meaning_heldout_acceptance.py tests/test_control_panel_restricted_runtime.py tests/test_ea11a_local_chat_circuit.py
```

Use the normal repository pytest configuration and fixtures. If a justified
isolated harness needs to disable unrelated plugin autoload or override
pytest options, record the exact environment, flags, affected fixtures and
scope; never omit a required fixture or assertion. Collection is not
execution. Check that `test_exact_chunk_rendered_queue` and
`test_authenticated_suggestion_provenance_in_rendered_queue` actually ran
rather than skipped: they invoke Node on the Flask-rendered handler with
the genuine route payload on stdin. Standalone JS uses the embedded code
and a test DOM/transport, not a live browser. Do not manually invoke
`--route` without its real fixture, or switch a large script back to
`node -e` (the Windows command-length repair is already canonical).

Reproduce the original failure in the separate BASE checkout when practical
using only the exact candidate regression test files needed for the RED
probe; record the deliberate test overlay and hash both revisions' production
files before and after. For #376 the new actual Flask positive advice test
should see the absent route on BASE, and the candidate standalone UI test
should see the absent verified-chunk advisory control. A missing dependency,
collection error or wrong fixture is not a meaningful RED. Candidate tests
must run on their unmodified candidate versions. Add independent synthetic
controls outside tracked implementation files instead of weakening tests.

### D. Evidence and stop/park/resume decision

Record the following in the existing relay for the exact tested SHA:

- PR, task, BASE, HEAD, tree and compare; clean/partial source receipts
  and the hashes of exercised fixtures and application code before/after.
- Runner and dependency preflight, actual commands, exit codes, counts
  (distinct tests/subtests, failures, skips, deselections and duration),
  baseline RED reason, HEAD GREEN, and whether the actual rendered
  payload/Node tests executed. Preserve failed attempts and explain any
  corrected environment/fixture mismatch before rerunning.
- Fresh authenticated route checks: absent/wrong consent, wrong identity,
  digest/version/ordinal/offset/hash and extra/duplicate fields; exactly
  one synthetic local generation with only the selected passage; malformed
  and unsupported quotes/remote model rejected; stale selection, navigation,
  save/reinspection and source changes before send or during generation
  refuse advice; no durable write or association grant. Check ordinary save
  after advice and reopen from the same disposable store (new memory and
  panel instance), verify receipt/chunks, exact original and recall, and
  verify that unsaved advice did not become persisted approval or recall
  metadata. Use existing authenticated helpers and add a fresh independent
  reopen probe if the supplied test stops at save. Record whether reopen
  was in-process or process-separated; adjacent restart tests do not prove
  this specific advice-to-save workflow.
- Any existing exact-head CI evidence: inspect actual job commands and
  skips, not just green status. Do not start a new run for this recovery.
  Synthetic transport evidence is scoped engineering only; real inference,
  native Windows and installed-runtime acceptance remain separate.

**Proceed to independent TEST** only on a fresh coordinator dispatch when
an authorized trusted runner passes the relevant preflight and exact source
and fixtures are obtainable. Run the required actual focused tests and
fresh controls; report results under the existing TEST rules. A confirmed
behavioral defect is a FIX handoff, not a dependency retry.
**Stop and report BLOCKED/PARTIAL** if trusted imports, runner startup,
exact source, Node, or required actual Flask/reopen tests remain unavailable.
Preserve successful subsets and the exact parked branch, identify the
smallest missing prerequisite, and route to 5 ORCHESTRATOR. A subsequent
activation with no materially changed prerequisite is not a recovery plan.
Resume only on an explicit new assignment after recorded evidence of the
available runner/source; repeat preflight and independent exact-head tests.
No static guide check, compile, collection, AST/VM substitute, earlier FIX
pass, or unrelated RC can authorize integration. #234 remains separate;
RELEASE_STOP and all existing gates remain in force.

## Diagnostic self-test

```text
python -I -B -m unittest discover -s tests -p test_offline_test_readiness.py -v
```

Synthetic checks exercise missing metadata/modules, available subsets,
missing source, cache states, wheel filenames, non-executed RC manifests
and exit status without installing or starting anything.
