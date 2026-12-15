# Elysia engineering handoff | ASTRA 01–36

**Goal.** A person can work in chat, attach a document, correct a fact, switch tasks and come back later. Elysia should preserve the evidence, know which conclusions still hold, and explain the next useful action. The same mechanisms should support a class schedule, a research project or an estimate. Keep occupation, units, language and currency in task data.

This is a proposal and a reproducible diagnostic. [Master authority](https://github.com/MsElysia/Elysia/issues/11), AGENTS.md and existing protections apply. The [manual](https://github.com/MsElysia/Elysia/issues/212) and [automatic](https://github.com/MsElysia/Elysia/issues/233) orchestrators own selection and dispatch. Preserve active work. Check for an existing fix or assignment before starting any item. No runtime change, deployment, provider use or autonomy is requested here.

## Start with the risks to saved work

1. **Conversation ownership (03–04).** Reproduce on current code first. In the [earlier dashboard](https://github.com/MsElysia/Elysia/blob/df95ac50018005d557f9d19697872031fb62b6ab/project_guardian/ui_control_panel.py#L2118-L2217), two synthetic jobs shared revision 2. With the second panel delayed, failed or superseded by a late first response, six simulated saves replaced the second task's pending step and stripped its binding. Test delayed responses in both orders, unchanged Save and edited Save. Bind visible fields, selection and mutation to one conversation ID and revision. Reject stale selections. Require both records and checkpoints unchanged on a rejected save, plus a normal successful switch after restart.
2. **Acknowledged work (20–22).** At [a68bdc3e](https://github.com/MsElysia/Elysia/tree/a68bdc3e8ecd5550635108c8482d59d4e12d6f28), two writer processes across two forced schedules retained two of four acknowledged feedback entries. Both tasks survived each run. Sequential controls retained four. Coordinate the existing store's read, deduplication, replacement and readback. Keep tool execution outside that section. Repeat with independent processes, reversed order, crash before acknowledgement and duplicate receipt. Require one contribution per execution, no silent lost writes and no replay of external effects. Compare [227](https://github.com/MsElysia/Elysia/pull/227) and [228](https://github.com/MsElysia/Elysia/pull/228) before proposing recovery code. Preserve unresolved intent across checkpoints and retention limits.
3. **One current account of work (02, 08, 11, 14, 16–19, 23–24, 35–36).** Run the reproduction below. Let chat, resume and the task panel use the same read-only assessment of current prerequisites. Keep original execution receipts for history. Recheck identity, access and applicability before using a result. A completed step can still have an expired result.

## Reproduce the third finding

From the repository root in a disposable checkout run `python -B tools/astra_resume_probe.py`. This standalone diagnostic creates a temporary store, uses local synthetic documents and opens three separate Python processes. An offline stub exercises the deterministic drafting fallback. The probe imports selected modules without initializing GuardianCore. Successful exit means observations were collected. It does not certify correctness.

On the selected source files at [423002b9](https://github.com/MsElysia/Elysia/tree/423002b94027846ae49198a474996514c2be26c2), the resumed state has no outstanding steps. The total is stale and fails evaluation. The draft step passes even though the saved draft is stale. The earlier [515a9c84](https://github.com/MsElysia/Elysia/tree/515a9c84a7d395639c3aff26667b66dcd5c875a7) experiment intercepted chat input. Four of eleven controlled observations combined a stale preview with no remaining work. These Linux observations do not establish a live model answer or native Windows behavior.

| Scenario | Expected result for independent verification |
|---|---|
| Travel 120 plus lodging 80, change travel to 150, restart | Offer recalculation first. Keep lodging valid. Suppress the old 200 preview from current answers. |
| Recalculate to 230, restart | Offer drafting next. A premature draft must respect the aggregate guard. |
| Rebuild the draft, restart | Only the new result is current. Draft remains unapproved. |
| Change unrelated parking | Preserve valid expenses and draft. |
| Withdraw search authority or remove a required source | Expose the missing prerequisite without disclosing blocked evidence or replaying an effect. |
| Edit a file outside the application | Distinguish historical snapshot from a live question. A live answer needs a permitted version check or clear uncertainty. |

Trace [pending lists](../project_guardian/conversation_continuity.py#L546-L560), [reopening](../project_guardian/conversation_continuity.py#L3034-L3082), [dependency detection](../project_guardian/capability_composition.py#L549-L598) and [chat assembly](../project_guardian/ui_control_panel.py#L7349-L7377). Follow affected steps transitively with cycle detection. Recheck the final join. Preserve unaffected work. Review [FOA-002 parking history](https://github.com/MsElysia/Elysia/issues/233#issuecomment-7111511399) before reuse. Test checkpoint size under correction. Keep bulky evidence local and avoid duplicating it in history.

## Retrieval and learning after integrity checks

**Evidence selection (10, 25, 30–34).** Extend [context navigation](https://github.com/MsElysia/Elysia/issues/189) and [approved associations](https://github.com/MsElysia/Elysia/issues/234) using existing receipts. At 515a9c84, 100 synthetic stores each retained eleven similarly worded notices and one opposing notice. The opposing claim reached model input 49 times. Widening the candidate pool from six to twelve recovered all 100 but missed ten of ten known paraphrases. A test-only grouping rule recognized those ten. It preserved the exact original supporting document in only 18 of 100 crowded prompts. ASTRA 32 was a simulation, followed by importer and restart tests in 33.

Check scope before grouping. Keep all supporting IDs locally, select the authorized source before shortening the prompt and verify the required excerpt actually fits. A filename, upload order or majority cannot establish which version governs. Flag incomplete coverage separately from disagreement. Test scope changes, renamed copies, corrections without lexical overlap and final byte limits. Compare against unchanged retrieval. A previously skipped route can justify a bounded retry when evidence changes. Cap work and record unsuccessful routes.

**Outcome quality (06–07, 21–22, 25–27).** Separate tool execution, objective verification, currency and permission. Test conflicting reports, wrong units, duplicate sources, incomplete search and appropriate abstention. A correct refusal can earn credit for following the method while the objective remains open. Transfer the method across tasks without carrying private facts or access rights. Keep learned rankings advisory until verified on unseen tasks.

**Prompts and reasoning (12–15, 27–30).** Trace the loaded provider adapter before repairing historical planner or voice code. At [503d416b](https://github.com/MsElysia/Elysia/blob/503d416b8fb680241b0495da6f73adeffe1cf7b5/project_guardian/prompt_evolver.py#L289), replay did not reliably attribute use to the tested prompt version. Use a fake provider to test direct and awaited responses, fallback identity, disabled providers, and prompt version attribution across restart. Compare deterministic checks with one bounded [AI logic gate](https://github.com/MsElysia/Elysia/issues/191) on ambiguous evidence. Require a measurable gain before deeper composition. Keep permissions, budgets and verification in host code.

## Handoffs that scale (01, 05, 08–09, 28–29, 34A–35)

Apply [orbital composition](https://github.com/MsElysia/Elysia/issues/226) to a single accepted task. When history grows, transfer a compact reference and recover evidence locally. In 100 synthetic handoffs a 112-byte reference recovered the approved source as often as a 972-byte list of IDs. This comparison assumes a trusted local store and excludes lookup costs. A revision alone missed changed underlying content.

When the next necessary check itself cannot fit, let the orchestrator split it into verifiable children sharing the original scope, budget and retry limit. Keep one active manual stage. Queue a question against only the blocked step. Use a template for a known choice, remember the answer within its scope and continue eligible work. Recombine and independently verify the parent outcome. No automatic chat-window detection or parallel dispatch is assumed.

Use the existing relay to record parent goal, exact source revision, accepted step, dependencies, outstanding evidence, remaining budget and next action. Keep a destination for each verified staging improvement. Verify on canonical before claiming delivery. Retain superseded investigations by reference. Avoid opening a separate issue per experiment.

**Resume here.** Compare permitted exact-source rechecks against rescanning on a live request. Include changed, unchanged, missing, unrelated and inaccessible sources and deliberate snapshots. Measure missed invalidations, unauthorized disclosures, repeated work, bytes read, latency and unnecessary questions. Keep distributed or economic participation gated on demonstrated local reliability and explicit owner control.
