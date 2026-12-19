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
RC runner's direct prerequisites and literal list of test files. With no
profile the report checks all groups, including candidate-specific source.

The script uses only the standard library, checks top-level module discovery
and installed distribution metadata independently, and reports versions.
It does not import third-party packages, load pytest plugins, execute the app,
run tests, start providers, or access the network. `-I -B` excludes inherited
Python search paths and bytecode writes; use the same trusted interpreter
environment for actual testing and disclose any intentionally different
environment. A discoverable module plus metadata does not prove version
compatibility, a complete transitive closure, or a successful import.

- `PREREQUISITES_DISCOVERABLE`: the named direct prerequisites and required
  source files were found. Actual execution still required.
- `BLOCKED`: a package/module, source file or RC test list is missing or
  incomplete. Exit 2 if any selected subset is blocked; otherwise exit 0.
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

## Diagnostic self-test

```text
python -I -B -m unittest discover -s tests -p test_offline_test_readiness.py -v
```

Synthetic checks exercise missing metadata/modules, available subsets,
missing source, cache states, wheel filenames, non-executed RC manifests
and exit status without installing or starting anything.
