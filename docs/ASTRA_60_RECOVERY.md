# ASTRA 60: durable synthesis recovery and truthful outcome learning

Date: December 17, 2026 (America/New_York).

Status: isolated development candidate, independently reviewed and tested on
synthetic Linux task workflows. This is not canonical integration, a full browser
session, live-model evaluation, native Windows acceptance, or deployment.
The rolling architectural checkpoint remains PR #260; this file is test evidence.

## Source identity and ownership

- Canonical parent: `a074070df73de0d1c9bab6c9f4bb4b66270bf4d8`.
- Canonical complete tree: `ad09a4061193d9e8c3caf7b630f731e5c2023287`.
- Review branch: `astra/synthesis-recovery-a074070d`.
- Actual task path: `ConversationStore.execute_verified_bound_step` ->
  `compose.synthesize` -> verification -> persistence -> outcome feedback ->
  restart/context -> evaluation/replan/operator review.
- Source changes: `project_guardian/conversation_continuity.py` and
  `project_guardian/composition_outcome_feedback.py`.
- Manual #212 retains its structured-memory-answer assignment. AUTO #233 retains
  document-digest binding. This candidate does not alter their chat/UI or document
  search files. Reconcile any shared continuity changes against accepted live
  source before integration; an earlier exact-head result does not certify a merge.

The runner reconstructed the full canonical source from the supplied GitHub
archive plus 53 authenticated pinned file reads. Every changed blob matched its
GitHub SHA; `git write-tree` matched the canonical tree above. The local snapshot
commit has synthetic metadata and is not represented as the remote commit. Source
identity rests on the complete tree and blob checks. Publication uses the actual
canonical commit as parent.

## Reproduced failure and behavior after the repair

Canonical discarded a failed synthesis attempt after both model replies and its
host fallback failed postchecks. Reopening recovered `execution_status=none`,
which prevented useful failure evaluation. Successful host fallback also lacked
machine-readable origin, so learning could credit the model strategy.

The repair preserves a failed attempt, bounded execution history, failure category
and generation provenance. It leaves the task pending and retains the original
objective, completion condition, verified upstream work, next action and edit
revision. It refreshes the recovery checkpoint at that same revision. If only the
secondary checkpoint write fails, the error identifies partial persistence and
the next model context uses the authoritative saved task state. If the primary
write fails, there is no claim of a durable attempt and no learning receipt.

Replaying a retained failed execution ID does not call the model again. A retry
uses a fresh ID and fresh request authorization. Replanning preserves the original
goal and completed work. Malformed archived failures are diagnosed before
execution without deleting or rewriting the stored evidence.

The host records only generation origin, at most two model attempts, and bounded
failure enums. Rejected model text and raw provider errors do not enter this
provenance. The origin travels with the receipt, result, history and saved draft.

| Actual outcome | Recorded task/output outcome | Model-strategy quality evidence |
|---|---|---|
| Verified model reply, including bounded retry | Success | Success |
| Rejected model output, then verified host fallback | Success | Failure |
| Model generation exceptions only, then verified fallback | Success | Excluded |
| Generation exceptions only, then rejected host fallback | Failure | Excluded |
| Rejected output plus generation exception | Actual final outcome | Failure |
| Old success with no trustworthy origin | Preserved unchanged | Excluded |

Output success and strategy success are separate fields. This avoids both false
credit and survivor bias. One population test produces 12 useful outputs but
correctly records only 2 model-strategy successes in 12 observations. The
independent document-based suite records 10 successes in 30 observations despite
30 useful outputs. Outage-only attempts do not supply model-quality evidence.

## Verification

Environment: Linux, CPython 3.12.16, pytest 9.2.0. All data and model responses were
synthetic. Tests exercise real production task APIs and postchecks; explicit disk
failure tests inject only the failing filesystem boundary. The existing isolated
test package shell avoids unrelated GuardianCore startup. No paid or hosted CI
was started.

The final matched canonical baseline uses the identical two new acceptance files
with unchanged canonical production code: **36 failed**, with no collection or
setup error. The repaired candidate plus related regressions: **90 passed in
3.00 seconds**. The final run disables unrelated third-party pytest plugins.

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=.:tests python -B -m pytest -q --tb=short \
  tests/test_synthesis_recovery.py \
  tests/test_synthesis_recovery_independent.py \
  tests/test_capability_composition.py \
  tests/test_adaptive_replan.py \
  tests/test_composition_outcome_feedback.py \
  tests/test_comparable_outcome_learning.py \
  tests/test_conversation_continuity.py \
  tests/test_stale_model_context.py \
  tests/test_resumed_model_payload.py \
  tests/test_correction_resume_canonical.py
```

The first combined run stopped during collection because an existing resumed-task
test imports a sibling fixture module. Adding `tests` to `PYTHONPATH` resolved the
runner path; no production or existing test source was changed for that error.

An independent reviewer authored the observatory-document suite and found two
additional defects before acceptance: malformed archive values raised raw Python
exceptions, and a failed deterministic fallback incorrectly penalized a model
that never returned output. Both were repaired and independently retested.
The independent suite passed all 18 cases on the final production blobs; its
portable repository copy changes only the source-root locator.

| Verified file | Git blob SHA |
|---|---|
| `project_guardian/conversation_continuity.py` | `5fb06882a57bbf15fbebd6fd6db550ff7ce0f481` |
| `project_guardian/composition_outcome_feedback.py` | `0dd239f246b6f4fc1a8bfb3d5abe135dcbe6c0a8` |
| `tests/test_synthesis_recovery.py` | `9155f72c2f79ceac5f6605273c88adf65ecda641` |
| `tests/test_synthesis_recovery_independent.py` | `af49e2fed6b9ca7cfdc00cfa6ae97811e5d466e2` |

Changed-file secret scanning and `git diff --check` passed. All generated
provenance is bounded, diagnostic data rather than personal memory.

## AUTO caller blocker resolved separately

Supplemental independent evidence is recorded in
[#233 comment 7822503097](https://github.com/MsElysia/Elysia/issues/233#issuecomment-7822503097).
The actual document-task caller suite passed 7/7 on each complete pinned tree:

| Source revision | Complete tree |
|---|---|
| `ff64d52d33f3ebaae325313b691139b800b88003` | `2021ad611da8d1ad74c316ecfcfd4748e60ac063` |
| `42cdc0f065af0c4015c34141e2bf6c3b3256bb0c` | `2ab90fa7895127b558703ef5110754fa78b25d12` |

A separate real-caller corruption probe incorrectly completed three malformed
evidence cases on the base and rejected them on the candidate; valid evidence
completed on both. The issue comment includes executable probe source and limits.
The AUTO coordinator must reconcile this evidence and choose its next transition.
No source or branch was integrated by that supplemental review.

## Limits, integration and recovery

- This repair covers `compose.synthesize`; it does not retroactively establish
  provenance for other drafting capabilities or historical unknown outcomes.
- Quality means existing host postchecks, not general semantic truth or a measured
  per-model benchmark. Generation exceptions are absence of output, not proof of
  a particular service outage. Advisory rankings grant no authority.
- Failure deduplication follows existing bounded retained history and replan
  archives. This is not an unlimited cross-process execution ledger.
- Failure evidence remains durable when a secondary checkpoint write fails, but
  feedback is best-effort and no receipt is emitted for that partial write.
- The older AUTO caller still loses failure diagnostics on restart; its pending
  task remains safe. Treat a later port as a separate source reconciliation.
- Only integrate the reviewed changes through the established manual process,
  independently retest the resulting source, and perform post-integration checks.
  Preserve the active chat repair and prior staged architectural work.
- Rollback is a source revert of this isolated candidate after reconciling any
  later changes. There is no data migration. Preserve operational stores; unknown
  generation fields remain ordinary JSON metadata for older readers.

Canonical, main, release installations, provider settings, autonomy and operational
data were not changed by this activation. Native Windows and live-model acceptance
remain required before operational claims.
