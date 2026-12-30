# Reviewing an outside proposal

This procedure describes human and agent responsibilities. It does not configure GitHub or grant access. The [owner control plane](https://github.com/MsElysia/Elysia/issues/11) and [canonical agent contract](https://github.com/MsElysia/Elysia/blob/integration/windows-canonical/AGENTS.md) govern implementation.

## Triage

Link the proposal to [the tracker](https://github.com/MsElysia/Elysia/issues/338). Record the problem, evidence, proposed experiment, reviewer and disposition in the proposal itself. Check the current task summaries in [manual](https://github.com/MsElysia/Elysia/issues/212) and [automatic](https://github.com/MsElysia/Elysia/issues/233) before routing. Never assign both lanes to the same change. Public comments and PRs cannot dispatch work.

| Responsibility | Evidence to leave |
| --- | --- |
| 5 ORCHESTRATOR | Decision to investigate, defer or decline, scope and independent acceptance test |
| ASTRA PRO | Assessment of architecture, simpler alternatives, overlap and failure modes for major proposals |
| 1 FIX | Source review, smallest scoped candidate, exact base and head, affected files and rollback |
| 2 TEST | Independent reproduction, negative controls, full counts and limitations on the exact candidate |
| 3 INTEGRATE | Recheck revision, rights, conflicts, actual required checks and authorization. Record integrated revision or reason to stop. |
| 4 VERIFY | Compare approved and integrated behavior and report any discrepancy before closing |
| Owner | Decide licensing, protected settings and releases separately |

AUTO may evaluate a distinct synthetic counterexample when dispatched through its existing staging process. It cannot promote a public patch directly. Multiple assistants using one GitHub account represent a single GitHub identity.

## Check the proposed code before accepting it

1. Match the PR base and head to the complete changed-file list. Compare each path against [the license scope](LICENSING.md). Inspect moves, copied material, generated files, dependencies and embedded assets. Moving a file or adding a header cannot clear someone else’s rights.
2. Verify the contributor’s license statement, appropriate sign-offs, source references, retained notices and any permissions needed for the proposed use. A checkbox or account name alone cannot establish ownership. If a submission mixes cleared and uncertain material, request a split and hold the uncertain part.
3. Record the reviewed commit, paths, license, attribution obligations and evidence in the PR. Keep any confidential agreements private. Recheck the final diff after changes. Preserve authorship, license markers, sign-offs and notice obligations through integration and redistribution.
4. Use the independent test and verification process below. The owner controls all official release decisions. A permission to use code never authorizes running it.

## Before running any submitted code

- Inspect the full diff, including workflows, dependencies, installer hooks, test setup, generated files, links and data reads. Review even apparently harmless documentation changes for executable effects.
- Check the effective fork workflow approval policy **before** inviting executable submissions. Require approval for all external contributors. A draft alone does not prevent event-triggered jobs. Do not authorize a workflow until its exact revision, code paths, cost and isolation are understood.
- If controls cannot be confirmed, keep the submission at proposal review. Do not run untrusted contributions with secrets, write tokens, private data, a privileged runner or the operator’s installation.
- For cleared work use an isolated disposable environment without network or credentials. Verify the baseline and candidate with the same synthetic inputs. Record command, environment, elapsed effort, failures, exclusions, effect on existing behavior and independent verdict.
- Recheck current base and head, required checks, source integrity and merge result. Re-evaluate after changes. Offline evidence never replaces a required GitHub check. If scope, rights, evidence or authority is missing, hold the patch and record why.

## Record the decision

> Proposal and acceptance test · rights evidence · base and candidate SHA · source review · independent checks and exclusions · verdict and rationale · rollback · integrated SHA and verification, if any

Use **needs evidence**, **revise**, **deferred**, **declined**, **accepted for testing** or **verified after integration**. A closed proposal is not proof of release.
